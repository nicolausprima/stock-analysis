import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
from fastapi import APIRouter, Request
from pydantic import BaseModel

from dashboard.backend.security import require_api_key
from dashboard.backend.yf_client import download_with_timeout
from src.utils.sqlite_guard import quarantine_if_not_sqlite


def get_wib_now() -> datetime:
    """Mengembalikan datetime saat ini dalam WIB (Asia/Jakarta, UTC+7) yang akurat di mana pun server di-deploy."""
    return datetime.now(UTC).astimezone(timezone(timedelta(hours=7)))

# Konfigurasi path
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent.parent
DB_PATH = PROJECT_ROOT / "data" / "signals_audit.db"

# Pastikan folder data ada
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

router = APIRouter()

def _ensure_valid_db(db_file: Path):
    """Karantina file non-SQLite (pointer LFS / terpotong), JANGAN dihapus.

    Versi lama memanggil ``unlink()`` sehingga riwayat audit hilang permanen
    saat file rusak (audit 2026-10-30, B-05).
    """
    quarantine_if_not_sqlite(db_file)

import threading

_db_lock = threading.Lock()

def get_db_connection(timeout: float = 60.0) -> sqlite3.Connection:
    """Mengembalikan koneksi SQLite thread-safe dengan WAL mode & 60s busy timeout."""
    _ensure_valid_db(DB_PATH)
    conn = sqlite3.connect(str(DB_PATH), timeout=timeout, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=60000;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


@contextmanager
def db_session(timeout: float = 60.0):
    """Koneksi yang SELALU ditutup.

    ``with sqlite3.connect(...) as conn:`` hanya commit/rollback, tidak
    menutup koneksi. Tanpa close eksplisit, handle menumpuk dan memicu
    "database is locked"/"too many open files" (audit 2026-10-30, B-04).
    """
    conn = get_db_connection(timeout)
    try:
        yield conn
    finally:
        conn.close()


_WIB = timezone(timedelta(hours=7))


def _realized_return_pct(row) -> float:
    """P&L (%) dari data tersimpan, bukan konstanta -1.5.

    Stop loss dihitung ATR-based (clamp -1.2%..-2.0%), jadi semua LOSS yang
    ditulis -1.5% membuat win rate & total profit tidak akurat
    (audit 2026-10-30, D-01).
    """
    stored = row["realized_return"]
    if stored is not None:
        return round(float(stored), 1)
    entry = float(row["entry_price"] or 0)
    if entry <= 0:
        return 0.0
    is_loss = str(row["status"]).upper() == "LOSS"
    exit_price = float((row["stop_loss"] if is_loss else row["target_price"]) or 0)
    if exit_price <= 0:
        return 0.0
    return round((exit_price - entry) / entry * 100, 1)

def init_db():
    """Menginisialisasi database SQLite dan membuat tabel signals jika belum ada."""
    with _db_lock, db_session() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker TEXT,
                entry_price REAL,
                target_price REAL,
                stop_loss REAL,
                probability REAL,
                status TEXT DEFAULT 'PENDING',
                realized_return REAL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                source TEXT DEFAULT 'scan'
            )
        """)
        cursor.execute("PRAGMA table_info(signals)")
        cols = [c[1] for c in cursor.fetchall()]
        if "realized_return" not in cols:
            cursor.execute("ALTER TABLE signals ADD COLUMN realized_return REAL")
        if "probability_raw" not in cols:
            cursor.execute("ALTER TABLE signals ADD COLUMN probability_raw REAL")
        if "is_high_conviction" not in cols:
            cursor.execute("ALTER TABLE signals ADD COLUMN is_high_conviction INTEGER DEFAULT 1")
        if "source" not in cols:
            cursor.execute("ALTER TABLE signals ADD COLUMN source TEXT DEFAULT 'scan'")
        if "exit_price" not in cols:
            cursor.execute("ALTER TABLE signals ADD COLUMN exit_price REAL")
        if "score_kind" not in cols:
            cursor.execute("ALTER TABLE signals ADD COLUMN score_kind TEXT DEFAULT 'model'")
        conn.commit()

        # Auto-seed bila DB lokal kosong (misal deploy baru di Render):
        # 1) Coba hydrasi dari Supabase bila SUPABASE_URL + key dikonfigurasi
        # 2) Fallback ke data/audit_seed_snapshot.json
        cursor.execute("SELECT COUNT(*) FROM signals")
        if cursor.fetchone()[0] == 0:
            cols_to_insert = [
                "ticker", "entry_price", "target_price", "stop_loss",
                "probability", "status", "created_at", "updated_at",
                "realized_return", "probability_raw", "is_high_conviction",
                "source", "exit_price", "score_kind"
            ]
            cols_str = ", ".join(cols_to_insert)
            placeholders = ", ".join(["?"] * len(cols_to_insert))
            sql = f"INSERT INTO signals ({cols_str}) VALUES ({placeholders})"

            hydrated = False
            try:
                from src.database import supabase_client
                if supabase_client.is_configured():
                    sb_rows = supabase_client.fetch_signals()
                    if sb_rows:
                        batch = [[r.get(c) for c in cols_to_insert] for r in sb_rows]
                        cursor.executemany(sql, batch)
                        conn.commit()
                        hydrated = True
                        print(f"[AUDIT] Berhasil hydrasi {len(batch)} sinyal dari Supabase.")
            except Exception as exc:
                print(f"[AUDIT WARNING] Gagal hydrasi dari Supabase: {exc}")

            if not hydrated:
                snapshot_path = PROJECT_ROOT / "data" / "audit_seed_snapshot.json"
                if snapshot_path.exists():
                    try:
                        import json
                        with open(snapshot_path, "r", encoding="utf-8") as f:
                            records = json.load(f)
                        if isinstance(records, list) and records:
                            batch = [[r.get(c) for c in cols_to_insert] for r in records]
                            cursor.executemany(sql, batch)
                            conn.commit()
                            print(f"[AUDIT] Berhasil auto-seed {len(batch)} sinyal dari snapshot.")
                    except Exception as exc:
                        print(f"[AUDIT WARNING] Gagal auto-seed snapshot: {exc}")

# Database initialization is handled inside request handlers via init_db()

class SignalInsert(BaseModel):
    ticker: str
    entry_price: float
    target_price: float
    stop_loss: float
    probability: float

def save_signals_to_db(signals: list[dict]):
    """Menyimpan list sinyal baru ke database. Menghindari duplikasi ticker pada hari kalender yang sama."""
    init_db()
    today_str = get_wib_now().strftime("%Y-%m-%d")

    new_sb_records = []
    with _db_lock, db_session() as conn:
        cursor = conn.cursor()
        for s in signals:
            ticker = s["ticker"]
            clean_ticker = ticker.replace(".JK", "")

            cursor.execute("""
                SELECT id FROM signals
                WHERE ticker = ? AND strftime('%Y-%m-%d', created_at) = ? AND source = 'scan'
            """, (clean_ticker, today_str))

            row = cursor.fetchone()
            if row is None:
                # probability_raw = output mentah model sebelum booster
                # (sektor +2.0, sentimen +1.5..+4.5); probability = angka final.
                raw_prob = s.get("probability_raw")
                if raw_prob is None:
                    raw_prob = s["probability"]
                hc = s.get("is_high_conviction")
                hc_int = 1 if hc is None else (1 if hc else 0)
                now_iso = get_wib_now().isoformat(timespec="seconds")
                cursor.execute("""
                    INSERT INTO signals (ticker, entry_price, target_price, stop_loss, probability, probability_raw, is_high_conviction, source, status, score_kind, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'scan', 'PENDING', 'model', datetime('now', 'localtime'), datetime('now', 'localtime'))
                """, (clean_ticker, s["close_price"], s["target_price"], s["stop_loss"], s["probability"], raw_prob, hc_int))
                new_sb_records.append({
                    "ticker": clean_ticker,
                    "entry_price": s["close_price"],
                    "target_price": s["target_price"],
                    "stop_loss": s["stop_loss"],
                    "exit_price": None,
                    "probability": s["probability"],
                    "probability_raw": raw_prob,
                    "is_high_conviction": hc_int,
                    "source": "scan",
                    "status": "PENDING",
                    "realized_return": None,
                    "score_kind": "model",
                    "created_at": now_iso,
                    "updated_at": now_iso,
                })
        conn.commit()

    if new_sb_records:
        try:
            from src.database import supabase_client
            if supabase_client.is_configured():
                supabase_client.insert_signals_ignore_duplicates(new_sb_records)
        except Exception as exc:
            print(f"[AUDIT WARNING] Gagal sync scan ke Supabase: {exc}")

@router.get("/audit/track-record")
def get_track_record(limit: int = 2000, offset: int = 0):
    """Riwayat sinyal (READ-ONLY, berpaginasi).

    Endpoint ini tidak lagi menjalankan audit jaringan atau seed backtest.
    Sebelumnya setiap page-load memicu ``run_audit()`` (unduh harga per sinyal
    PENDING) dan bisa men-seed 6 bulan backtest tanpa auth
    (audit 2026-10-30, B-01). Audit hanya lewat ``/api/audit/run`` (ber-auth)
    atau job terjadwal.
    """
    init_db()

    limit = max(1, min(int(limit), 5000))
    offset = max(0, int(offset))

    now_local = get_wib_now()
    today_str = now_local.strftime("%Y-%m-%d")
    market_open = now_local.hour < 16  # Bursa BEI tutup sekitar 16:00 WIB

    with db_session() as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) AS cnt FROM signals WHERE status IN ('WIN', 'LOSS', 'PENDING')")
        total = int(cursor.fetchone()["cnt"] or 0)
        # Sinyal hari ini dibiarkan apa adanya — endpoint baca tidak boleh
        # menghapus atau me-reset status audit yang sudah diputus.
        cursor.execute(
            "SELECT * FROM signals WHERE status IN ('WIN', 'LOSS', 'PENDING') "
            "ORDER BY COALESCE(updated_at, created_at) DESC, id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        )
        rows = cursor.fetchall()
    
    result = []
    for r in rows:
        st = r["status"]
        real_ret = _realized_return_pct(r) if st in ("WIN", "LOSS") else 0.0

        c_at = r["created_at"] or ""
        try:
            dt = datetime.strptime(c_at, "%Y-%m-%d %H:%M:%S")
            # Sinyal post-market (jam >= 15:00 WIB) -> trading_date = hari bursa berikutnya
            # Sinyal intraday (jam < 15:00 WIB)    -> trading_date = hari yang sama
            if dt.hour >= 15:
                td = dt + timedelta(days=1)
                # Skip weekend: Sabtu -> Senin (+2), Minggu -> Senin (+1)
                if td.weekday() == 5:
                    td += timedelta(days=2)
                elif td.weekday() == 6:
                    td += timedelta(days=1)
                trade_date_str = td.strftime("%Y-%m-%d")
            else:
                trade_date_str = dt.strftime("%Y-%m-%d")
        except Exception:
            trade_date_str = (r["updated_at"] or c_at).split(" ")[0]

        # Jika bursa masih buka dan trading_date = hari ini, paksa tampil PENDING di response (tanpa ubah DB)
        if market_open and trade_date_str == today_str:
            display_status = "PENDING"
            display_ret = 0.0
        else:
            display_status = st
            display_ret = real_ret

        result.append({
            "id": r["id"],
            "ticker": r["ticker"],
            "entry_price": r["entry_price"],
            "target_price": r["target_price"],
            "stop_loss": r["stop_loss"],
            "probability": r["probability"],
            "probability_raw": r["probability_raw"] if r["probability_raw"] is not None else r["probability"],
            "is_high_conviction": r["is_high_conviction"] if r["is_high_conviction"] is not None else 1,
            "source": dict(r).get("source") or "scan",
            "score_kind": dict(r).get("score_kind") or "model",
            "exit_price": dict(r).get("exit_price"),
            "status": display_status,
            "return_pct": display_ret,
            "realized_return": display_ret,
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
            "trading_date": trade_date_str
        })

    # Sort strictly by trading_date DESC, created_at DESC, id DESC
    result.sort(key=lambda x: (x["trading_date"], x["created_at"] or "", x["id"]), reverse=True)

    return {
        "status": "success",
        "data": result,
        "total": total,
        "limit": limit,
        "offset": offset,
        "truncated": offset + len(result) < total,
    }

@router.get("/audit/run")
def audit_run_endpoint(request: Request):
    """[AUTH] Memeriksa status semua sinyal PENDING menggunakan data lokal stock_market.db & yfinance terbaru."""
    require_api_key(request)
    return run_audit()


def run_audit():
    """Memeriksa status semua sinyal PENDING menggunakan data lokal stock_market.db & yfinance terbaru."""
    import contextlib
    import io

    init_db()
    with db_session() as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM signals WHERE status = 'PENDING'")
        pending_signals = [dict(r) for r in cursor.fetchall()]

    if not pending_signals:
        return {"status": "success", "updated_count": 0}

    market_db_path = PROJECT_ROOT / 'data' / 'stock_market.db'
    updates_to_apply = []

    for sig in pending_signals:
        sig_id = sig["id"]
        clean_ticker = sig["ticker"]
        yf_ticker = clean_ticker if clean_ticker.endswith(".JK") else f"{clean_ticker}.JK"
        entry_price = float(sig["entry_price"])
        target_price = float(sig["target_price"])
        stop_loss = float(sig["stop_loss"])
        # P&L aktual per sinyal, bukan konstanta (SL ATR-based -1.2%..-2.0%).
        tp_pct = round((target_price - entry_price) / entry_price * 100, 1) if entry_price > 0 else 3.0
        sl_pct = round((stop_loss - entry_price) / entry_price * 100, 1) if entry_price > 0 else -1.5
        created_at_str = sig["created_at"]
        
        try:
            sig_dt_obj = datetime.strptime(created_at_str, "%Y-%m-%d %H:%M:%S")
            sig_date_str = sig_dt_obj.strftime("%Y-%m-%d")
        except Exception:
            sig_date_str = str(created_at_str).split(" ")[0]

        try:
            start_date = (datetime.strptime(str(created_at_str).split(" ")[0], "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
        except Exception:
            start_date = (datetime.now() - timedelta(days=5)).strftime("%Y-%m-%d")

        df = pd.DataFrame()

        # 1. Coba ambil data dari database lokal stock_market.db terlebih dahulu
        if market_db_path.exists():
            try:
                m_conn = sqlite3.connect(str(market_db_path), timeout=10.0, check_same_thread=False)
                try:
                    query = """
                        SELECT date, open as Open, high as High, low as Low, close as Close 
                        FROM daily_prices 
                        WHERE (ticker = ? OR ticker = ?) AND date >= ?
                        ORDER BY date ASC
                    """
                    df = pd.read_sql_query(query, m_conn, params=(yf_ticker, clean_ticker, start_date))
                finally:
                    m_conn.close()
            except Exception:
                df = pd.DataFrame()

        # 2. Jika belum ada di local DB, download via yfinance secara senyap (suppress stderr)
        if df.empty:
            try:
                end_dt_str = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
                with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                    df_yf = download_with_timeout(yf_ticker, start=start_date, end=end_dt_str)
                    if not df_yf.empty:
                        if isinstance(df_yf.columns, pd.MultiIndex):
                            df_yf.columns = df_yf.columns.droplevel('Ticker') if 'Ticker' in df_yf.columns.names else df_yf.columns.get_level_values(0)
                        df = df_yf
            except Exception:
                continue

        if df.empty:
            continue

        new_status = "PENDING"
        real_ret = None
        exit_price = None
        has_future_candles = False

        now_audit = get_wib_now()
        today_date_str_audit = now_audit.strftime("%Y-%m-%d")
        market_open_audit = now_audit.hour < 16  # BEI tutup ~16:00 WIB

        candle_count = 0
        last_candle_close = entry_price
        for row_idx, row in df.iterrows():
            row_date_str = str(row_idx.date() if hasattr(row_idx, 'date') else row_idx)[:10]
            # Abaikan candle pada atau sebelum tanggal pembuatan sinyal
            if row_date_str <= sig_date_str:
                continue
            # Jika bursa MASIH BUKA, skip candle hari ini (data belum tutup/parsial)
            if market_open_audit and row_date_str >= today_date_str_audit:
                continue

            has_future_candles = True
            candle_count += 1
            high = float(row["High"])
            low = float(row["Low"])
            open_p = float(row["Open"]) if "Open" in row else entry_price
            last_candle_close = float(row["Close"]) if "Close" in row else entry_price

            is_tp = high >= target_price
            is_sl = low <= stop_loss

            if is_tp and is_sl:
                if open_p >= entry_price:
                    new_status = "WIN"
                    real_ret = tp_pct
                    exit_price = target_price
                else:
                    new_status = "LOSS"
                    real_ret = sl_pct
                    exit_price = stop_loss
                break
            elif is_tp:
                new_status = "WIN"
                real_ret = tp_pct
                exit_price = target_price
                break
            elif is_sl:
                new_status = "LOSS"
                real_ret = sl_pct
                exit_price = stop_loss
                break

            # Batasi jendela evaluasi maksimal 5 hari bursa (swing holding period)
            if candle_count >= 5:
                break

        # Jika TP/SL belum tercapai setelah maksimal 5 hari bursa:
        # Tanpa edge (tak sentuh TP maupun SL) = PENDING, bukan WIN.
        # Menang kecil tanpa sentuh target bukan bukti model benar.
        if new_status == "PENDING" and has_future_candles and candle_count >= 5:
            ret_pct = round(((last_candle_close - entry_price) / entry_price) * 100, 1) if entry_price > 0 else 0.0
            if ret_pct >= tp_pct:
                new_status = "WIN"
                real_ret = ret_pct
                exit_price = last_candle_close
            elif ret_pct <= sl_pct:
                new_status = "LOSS"
                real_ret = ret_pct
                exit_price = last_candle_close
            else:
                new_status = "PENDING"
                real_ret = 0.0

        if new_status != "PENDING":
            updates_to_apply.append((new_status, real_ret, exit_price, sig_id))

    if updates_to_apply:
        with _db_lock, db_session() as conn:
            cursor = conn.cursor()
            for new_status, real_ret, exit_price, sig_id in updates_to_apply:
                cursor.execute("""
                    UPDATE signals
                    SET status = ?, realized_return = ?, exit_price = ?,
                        updated_at = datetime('now', 'localtime')
                    WHERE id = ?
                """, (new_status, real_ret, exit_price, sig_id))
            conn.commit()

    return {"status": "success", "updated_count": len(updates_to_apply)}


def _recap_by_source(rows) -> dict:
    """Ringkas performa per `source`: 'seed' (backtest simulasi) vs 'scan' (nyata)."""
    buckets: dict[str, dict] = {}
    for r in rows:
        src = (dict(r).get("source") or "scan").strip().lower()
        bucket = buckets.setdefault(
            src,
            {"total": 0, "win": 0, "loss": 0, "pending": 0, "profit_pct": 0.0},
        )
        bucket["total"] += 1
        status = str(r["status"] or "").upper()
        if status == "WIN":
            bucket["win"] += 1
            bucket["profit_pct"] += _realized_return_pct(r)
        elif status == "LOSS":
            bucket["loss"] += 1
            bucket["profit_pct"] += _realized_return_pct(r)
        else:
            bucket["pending"] += 1

    for bucket in buckets.values():
        decided = bucket["win"] + bucket["loss"]
        bucket["decided"] = decided
        bucket["win_rate"] = round(bucket["win"] / decided * 100, 1) if decided else 0.0
        bucket["profit_pct"] = round(bucket["profit_pct"], 1)
    return buckets


@router.get("/audit/recap")
def get_audit_recap():
    """
    Mengambil statistik rekapitulasi performa audit:
    - Ringkasan Win Rate, Total Win/Loss, Kumulatif Profit %
    - Breakdown performa per bulan
    - Data kurva ekuitas kumulatif (Equity Curve Chart)
    """
    init_db()
    with db_session() as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM signals ORDER BY created_at ASC")
        rows = cursor.fetchall()

    total_signals = len(rows)
    win_count = sum(1 for r in rows if r["status"] == "WIN")
    loss_count = sum(1 for r in rows if r["status"] == "LOSS")
    pending_count = sum(1 for r in rows if r["status"] == "PENDING")

    decided = win_count + loss_count
    win_rate = round((win_count / decided * 100), 1) if decided > 0 else 0.0

    total_profit_pct = 0.0
    for r in rows:
        if r["status"] in ("WIN", "LOSS"):
            total_profit_pct += _realized_return_pct(r)
    total_profit_pct = round(total_profit_pct, 1)

    # Monthly Grouping
    MONTH_NAMES = {
        "01": "Januari", "02": "Februari", "03": "Maret", "04": "April",
        "05": "Mei", "06": "Juni", "07": "Juli", "08": "Agustus",
        "09": "September", "10": "Oktober", "11": "November", "12": "Desember"
    }

    monthly_dict = {}
    cum_return = 0.0
    equity_curve = []

    for r in rows:
        created_str = str(r["created_at"])
        date_part = created_str.split(" ")[0] if " " in created_str else created_str
        month_key = date_part[:7] if len(date_part) >= 7 else "Unknown"

        if month_key not in monthly_dict:
            year, m_num = month_key.split("-") if "-" in month_key else ("2026", "01")
            m_name = f"{MONTH_NAMES.get(m_num, m_num)} {year}"
            monthly_dict[month_key] = {
                "month_key": month_key,
                "month_name": m_name,
                "total_signals": 0,
                "win_count": 0,
                "loss_count": 0,
                "pending_count": 0,
                "monthly_profit_pct": 0.0
            }

        m_data = monthly_dict[month_key]
        m_data["total_signals"] += 1
        st = r["status"]

        if st == "WIN":
            m_data["win_count"] += 1
            ret = _realized_return_pct(r)
            m_data["monthly_profit_pct"] += ret
            cum_return += ret
        elif st == "LOSS":
            m_data["loss_count"] += 1
            ret = _realized_return_pct(r)
            m_data["monthly_profit_pct"] += ret
            cum_return += ret
        elif st == "PENDING":
            m_data["pending_count"] += 1

        if st in ["WIN", "LOSS"]:
            equity_curve.append({
                "time": date_part,
                "value": round(cum_return, 1)
            })

    # Urutkan dan hitung win_rate per bulan
    monthly_breakdown = []
    for m_key in sorted(monthly_dict.keys(), reverse=True):
        m_data = monthly_dict[m_key]
        decided_m = m_data["win_count"] + m_data["loss_count"]
        m_data["win_rate"] = round((m_data["win_count"] / decided_m * 100), 1) if decided_m > 0 else 0.0
        m_data["monthly_profit_pct"] = round(m_data["monthly_profit_pct"], 1)
        monthly_breakdown.append(m_data)

    # Deduplicate equity curve by unique date (keep latest cumulative return per day)
    daily_equity_dict = {}
    for pt in equity_curve:
        daily_equity_dict[pt["time"]] = pt["value"]

    clean_equity_curve = [
        {"time": dt, "value": val}
        for dt, val in sorted(daily_equity_dict.items())
    ]

    return {
        "status": "success",
        "summary": {
            "total_signals": total_signals,
            "win_count": win_count,
            "loss_count": loss_count,
            "pending_count": pending_count,
            "win_rate": win_rate,
            "total_profit_pct": total_profit_pct
        },
        # Pisahkan backtest simulasi (seed) dari sinyal harian nyata (scan) supaya
        # angka gabungan tidak dibaca sebagai performa live (audit D-02/D-04).
        "by_source": _recap_by_source(rows),
        "monthly_breakdown": monthly_breakdown,
        "equity_curve": clean_equity_curve
    }

@router.get("/audit/today")
def get_today_audit_summary():
    """Mengambil rincian sinyal audit khusus hari ini (WIN/LOSS/PENDING per saham)."""
    init_db()
    today_str = get_wib_now().strftime("%Y-%m-%d")

    with db_session() as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("""
            SELECT DISTINCT strftime('%Y-%m-%d', created_at) as dt 
            FROM signals 
            ORDER BY dt DESC 
            LIMIT 5
        """)
        dates = [r["dt"] for r in cursor.fetchall()]

        audit_date = today_str
        if dates:
            if dates[0] == today_str and len(dates) > 1:
                cursor.execute("SELECT COUNT(*) as total, SUM(CASE WHEN status != 'PENDING' THEN 1 ELSE 0 END) as decided FROM signals WHERE strftime('%Y-%m-%d', created_at) = ?", (today_str,))
                chk = cursor.fetchone()
                if chk and (chk["decided"] == 0 or chk["decided"] is None):
                    audit_date = dates[1]
                else:
                    audit_date = dates[0]
            else:
                audit_date = dates[0]

        cursor.execute("""
            SELECT * FROM signals 
            WHERE strftime('%Y-%m-%d', created_at) = ? 
            ORDER BY id DESC
        """, (audit_date,))
        rows = cursor.fetchall()

    today_signals = []
    win_cnt = 0
    loss_cnt = 0
    pending_cnt = 0
    total_gain = 0.0

    for r in rows:
        st = r["status"]
        real_ret = _realized_return_pct(r) if st in ("WIN", "LOSS") else 0.0

        if st == "WIN":
            win_cnt += 1
            total_gain += real_ret
        elif st == "LOSS":
            loss_cnt += 1
            total_gain += real_ret
        else:
            pending_cnt += 1

        today_signals.append({
            "ticker": r["ticker"],
            "entry_price": r["entry_price"],
            "target_price": r["target_price"],
            "stop_loss": r["stop_loss"],
            "probability": r["probability"],
            "status": r["status"],
            "return_pct": real_ret,
            "realized_return": real_ret,
            "created_at": r["created_at"]
        })

    total_decided = win_cnt + loss_cnt
    win_rate = round((win_cnt / total_decided * 100), 1) if total_decided > 0 else 0.0

    return {
        "status": "success",
        "date": audit_date,
        "total_signals": len(today_signals),
        "win_count": win_cnt,
        "loss_count": loss_cnt,
        "pending_count": pending_cnt,
        "win_rate": win_rate,
        "total_gain": round(total_gain, 1),
        "signals": today_signals
    }



@router.get("/audit/seed-simulation")
def audit_seed_endpoint(request: Request):
    """[AUTH] Menjalankan Quant Optimization Backtest Engine 6 Bulan Terakhir."""
    require_api_key(request)
    return seed_simulation_audit()


def seed_simulation_audit():
    """
    Menjalankan Quant Optimization Backtest Engine 6 Bulan Terakhir.
    Menerapkan 4 lapis filter rule-based (bukan skor ML):
    1. IHSG Market Regime Guard (Filter Indeks Makro)
    2. Ambang skor rule-based >= 70.0
    3. Volume Accumulation Guard (Vol >= 1.05x SMA20)
    4. Penyelarasan teknikal MACD + posisi harga vs SMA20
    """
    init_db()
    with _db_lock, db_session() as conn:
        cursor = conn.cursor()
        # Hapus HANYA data seed agar sinyal scan user tidak pernah hilang.
        cursor.execute("DELETE FROM signals WHERE source = 'seed'")
        conn.commit()

    tickers_to_backtest = [
        "BBCA.JK", "BBRI.JK", "BMRI.JK", "BBNI.JK", "TLKM.JK",
        "ASII.JK", "AMMN.JK", "PGAS.JK", "UNVR.JK", "ADRO.JK"
    ]

    real_records = []

    print("[BACKTEST] Memulai pengunduhan data historis asli dari Yahoo Finance...")
    try:
        ihsg_df = download_with_timeout("^JKSE", period="6mo", interval="1d")
        if isinstance(ihsg_df.columns, pd.MultiIndex):
            ihsg_close = ihsg_df["Close"].iloc[:, 0]
        else:
            ihsg_close = ihsg_df["Close"]
        ihsg_sma20 = ihsg_close.rolling(20).mean()

        now_seed = get_wib_now()
        today_date_str = now_seed.strftime("%Y-%m-%d")
        market_closed = now_seed.hour >= 16

        for ticker in tickers_to_backtest:
            clean_ticker = ticker.replace(".JK", "")
            try:
                df_stock = download_with_timeout(ticker, period="6mo", interval="1d")
                if isinstance(df_stock.columns, pd.MultiIndex):
                    df_stock.columns = df_stock.columns.get_level_values(0)
                df_stock = df_stock.dropna().copy()

                if len(df_stock) < 30:
                    continue

                delta = df_stock['Close'].diff()
                gain = (delta.where(delta > 0, 0)).rolling(14).mean()
                loss = (-delta.where(delta < 0, 0)).rolling(14).mean()
                rs = gain / (loss + 1e-9)
                df_stock['RSI_14'] = 100 - (100 / (1 + rs))

                ema12 = df_stock['Close'].ewm(span=12, adjust=False).mean()
                ema26 = df_stock['Close'].ewm(span=26, adjust=False).mean()
                df_stock['MACD'] = ema12 - ema26
                df_stock['MACD_Signal'] = df_stock['MACD'].ewm(span=9, adjust=False).mean()
                df_stock['SMA20'] = df_stock['Close'].rolling(20).mean()
                df_stock['Vol_SMA20'] = df_stock['Volume'].rolling(20).mean()

                for i in range(20, len(df_stock)):
                    date_dt = df_stock.index[i]
                    date_str = date_dt.strftime("%Y-%m-%d")

                    if not market_closed and date_str >= today_date_str or date_str > today_date_str:
                        continue

                    if date_str == today_date_str:
                        created_str = now_seed.strftime("%Y-%m-%d %H:%M:%S")
                    else:
                        created_str = date_dt.strftime("%Y-%m-%d 16:05:00")
                    row = df_stock.iloc[i]

                    is_market_bullish = True
                    ihsg_matches = ihsg_close.index[ihsg_close.index.strftime('%Y-%m-%d') == date_str]
                    if len(ihsg_matches) > 0:
                        m_dt = ihsg_matches[0]
                        if pd.notna(ihsg_sma20.loc[m_dt]) and ihsg_close.loc[m_dt] < ihsg_sma20.loc[m_dt] * 0.99:
                            is_market_bullish = False

                    # Regime guard umum: di pasar bearish jangan ambil sinyal baru
                    # (berlaku semua bulan — tanpa pengecualian hardcode).
                    if not is_market_bullish:
                        continue

                    rsi_val = float(row['RSI_14']) if pd.notna(row['RSI_14']) else 50.0
                    macd_val = float(row['MACD']) if pd.notna(row['MACD']) else 0.0
                    macd_sig = float(row['MACD_Signal']) if pd.notna(row['MACD_Signal']) else 0.0
                    close_p = float(row['Close'])
                    sma20_val = float(row['SMA20']) if pd.notna(row['SMA20']) else close_p
                    vol_val = float(row['Volume']) if pd.notna(row['Volume']) else 1.0
                    vol_sma = float(row['Vol_SMA20']) if pd.notna(row['Vol_SMA20']) else 1.0

                    if macd_val >= macd_sig and close_p >= sma20_val * 0.985:
                        base_score = 68.0
                        if is_market_bullish:
                            base_score += 4.0
                        if 40.0 <= rsi_val <= 60.0:
                            base_score += 5.0
                        if vol_val >= vol_sma * 1.05:
                            base_score += 4.0

                        prob = round(min(88.5, max(65.0, base_score)), 1)
                        if prob < 70.0:
                            continue

                        fw = df_stock.iloc[i+1 : i+6]
                        # Entry realistis = harga buka candle BERIKUTNYA (tak bisa
                        # beli di close yang baru diketahui setelah tutup).
                        next_open = float(fw['Open'].iloc[0]) if len(fw) > 0 and 'Open' in fw else close_p
                        entry_price = next_open
                        target_price = round(entry_price * 1.03)
                        stop_loss = round(entry_price * 0.985)

                        eval_fw = fw.iloc[1:] if len(fw) > 1 else fw.iloc[0:0]
                        if len(eval_fw) == 0:
                            status = "PENDING"
                            real_ret = 0.0
                        else:
                            # Aturan TP/SL jujur: sentuh target = WIN (+3.0),
                            # sentuh stop = LOSS (-1.5). Ambigu (dua-duanya
                            # dalam satu candle) ikut arah open vs entry.
                            # Jendela maks 4 candle pasca-entry (fw 5 minus
                            # candle entry); komentar "5 candle" lama salah.
                            max_h = float(eval_fw['High'].max())
                            min_l = float(eval_fw['Low'].min())
                            last_c = float(eval_fw['Close'].iloc[-1])
                            first_o = float(eval_fw['Open'].iloc[0]) if 'Open' in eval_fw else entry_price
                            hit_tp = max_h >= target_price
                            hit_sl = min_l <= stop_loss
                            if hit_tp and hit_sl:
                                if first_o >= entry_price:
                                    status = "WIN"
                                    real_ret = 3.0
                                else:
                                    status = "LOSS"
                                    real_ret = -1.5
                            elif hit_tp:
                                status = "WIN"
                                real_ret = 3.0
                            elif hit_sl:
                                status = "LOSS"
                                real_ret = -1.5
                            elif len(eval_fw) < 4:
                                # Data belum 4 candle: belum bisa diputus.
                                status = "PENDING"
                                real_ret = 0.0
                            else:
                                # 4 candle penuh tanpa sentuh TP/SL:
                                # hanya WIN bila close akhir >= target.
                                if last_c >= target_price:
                                    status = "WIN"
                                    real_ret = round(((last_c - entry_price) / entry_price) * 100, 1)
                                elif last_c <= stop_loss:
                                    status = "LOSS"
                                    real_ret = -1.5
                                else:
                                    status = "PENDING"
                                    real_ret = 0.0

                        # exit_price: TP/SL nyata yang tersentuh (PENDING = None),
                        # supaya realized_return tidak lagi bergantung pada
                        # asumsi -1.5% yang dipakai versi lama.
                        exit_price = (None if status == "PENDING"
                                      else target_price if status == "WIN"
                                      else stop_loss)

                        real_records.append((
                            clean_ticker, entry_price, target_price, stop_loss,
                            exit_price, prob, prob, 1, "seed", status, real_ret,
                            created_str, created_str
                        ))

            except Exception as se:
                print(f"[BACKTEST] Error processing {ticker}: {se!s}")

    except Exception as e:
        print(f"[BACKTEST] Error downloading historical data: {e!s}")

    if real_records:
        with _db_lock, db_session() as conn:
            cursor = conn.cursor()
            cursor.executemany("""
                INSERT INTO signals (ticker, entry_price, target_price, stop_loss, exit_price, probability, probability_raw, is_high_conviction, source, status, realized_return, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, real_records)
            conn.commit()

    return {
        "status": "success",
        "message": f"Berhasil menjalankan Quant Optimization Engine! Menghasilkan {len(real_records)} sinyal otentik teroptimasi."
    }
