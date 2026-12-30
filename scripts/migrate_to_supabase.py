"""One-shot migration / sync script: local SQLite & JSON -> Supabase (PostgREST).

Usage (PowerShell):
    $env:SUPABASE_URL = "https://<project-ref>.supabase.co"
    $env:SUPABASE_SERVICE_ROLE_KEY = "<service-role-key>"
    python scripts/migrate_to_supabase.py

Flags:
    --skip-signals     Lewati upload tabel public.signals
    --skip-snapshots   Lewati upload tabel public.recommendation_snapshots
    --dry-run          Validasi data tanpa kirim request ke Supabase
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import sys
from pathlib import Path
from urllib import error, request

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"

SIGNAL_COLUMNS = (
    "ticker",
    "entry_price",
    "target_price",
    "stop_loss",
    "exit_price",
    "probability",
    "probability_raw",
    "is_high_conviction",
    "status",
    "realized_return",
    "source",
    "score_kind",
    "created_at",
    "updated_at",
)


def _sanitize_json(obj: object) -> object:
    """Ubah NaN/Infinity menjadi None agar valid JSON bagi PostgREST."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_json(v) for v in obj]
    return obj


def _postgrest_request(
    base_url: str,
    service_key: str,
    method: str,
    path: str,
    payload: object,
    prefer: str = "return=minimal",
) -> None:
    url = f"{base_url.rstrip('/')}/rest/v1/{path.lstrip('/')}"
    clean_payload = _sanitize_json(payload)
    body = json.dumps(clean_payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    req = request.Request(
        url=url,
        data=body,
        method=method,
        headers={
            "apikey": service_key,
            "Authorization": f"Bearer {service_key}",
            "Content-Type": "application/json",
            "Prefer": prefer,
        },
    )
    try:
        with request.urlopen(req, timeout=30) as resp:
            resp.read()
    except error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Supabase HTTP {exc.code} pada {path}: {detail}") from exc


def _load_local_signals(scan_only: bool = False) -> list[dict]:
    db_path = DATA_DIR / "signals_audit.db"
    if db_path.exists():
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            cur = conn.execute("PRAGMA table_info(signals)")
            available = {row[1] for row in cur.fetchall()}
            cols = [c for c in SIGNAL_COLUMNS if c in available]
            where = " WHERE source = 'scan'" if scan_only and "source" in available else ""
            rows = conn.execute(f"SELECT {', '.join(cols)} FROM signals{where} ORDER BY id ASC").fetchall()
            records = []
            for r in rows:
                item = {c: r[c] for c in cols}
                item["ticker"] = str(item.get("ticker") or "").replace(".JK", "")
                item["is_high_conviction"] = 1 if item.get("is_high_conviction") in (1, True, "1") else 0
                item["source"] = item.get("source") or "scan"
                item["score_kind"] = item.get("score_kind") or "model"
                item["status"] = item.get("status") or "PENDING"
                records.append(item)
            return records
        finally:
            conn.close()

    snapshot_path = DATA_DIR / "audit_seed_snapshot.json"
    if snapshot_path.exists():
        raw = json.loads(snapshot_path.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            items = [
                {
                    **{c: r.get(c) for c in SIGNAL_COLUMNS},
                    "ticker": str(r.get("ticker") or "").replace(".JK", ""),
                    "is_high_conviction": 1 if r.get("is_high_conviction", 1) in (1, True, "1") else 0,
                    "source": r.get("source") or "scan",
                    "score_kind": r.get("score_kind") or "model",
                    "status": r.get("status") or "PENDING",
                }
                for r in raw
            ]
            if scan_only:
                items = [x for x in items if x["source"] == "scan"]
            return items
    return []


def _load_snapshot(slot: str, filename: str) -> dict | None:
    path = DATA_DIR / filename
    if not path.exists():
        return None
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        return None
    return {
        "slot": slot,
        "schema_version": int(payload.get("schema_version") or 2),
        "data_date": payload.get("data_date"),
        "generated_at": payload.get("generated_at"),
        "payload": payload,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Migrasi data lokal AKSA ke Supabase")
    parser.add_argument("--skip-signals", action="store_true")
    parser.add_argument("--skip-snapshots", action="store_true")
    parser.add_argument("--scan-only", action="store_true", help="Upload hanya baris source='scan' (aman untuk cron harian)")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--batch-size", type=int, default=100)
    args = parser.parse_args()

    base_url = os.environ.get("SUPABASE_URL", "").strip()
    service_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()

    if not args.dry_run and (not base_url or not service_key):
        print("ERROR: set SUPABASE_URL dan SUPABASE_SERVICE_ROLE_KEY terlebih dahulu.", file=sys.stderr)
        return 1

    if not args.skip_signals:
        signals = _load_local_signals(scan_only=args.scan_only)
        print(f"[signals] Siap upload {len(signals)} baris.")
        if not args.dry_run and signals:
            for i in range(0, len(signals), args.batch_size):
                chunk = signals[i : i + args.batch_size]
                _postgrest_request(
                    base_url,
                    service_key,
                    "POST",
                    "signals",
                    chunk,
                    prefer="return=minimal,resolution=ignore-duplicates",
                )
                print(f"[signals] Uploaded {min(i + args.batch_size, len(signals))}/{len(signals)}")

    if not args.skip_snapshots:
        for slot, fname in (("latest", "latest_recommendations.json"), ("prev", "latest_recommendations.prev.json")):
            row = _load_snapshot(slot, fname)
            if row is None:
                print(f"[snapshots] Skip {slot} ({fname} tidak ditemukan).")
                continue
            print(f"[snapshots] Siap upsert slot='{slot}' data_date={row['data_date']}.")
            if not args.dry_run:
                _postgrest_request(
                    base_url,
                    service_key,
                    "POST",
                    "recommendation_snapshots?on_conflict=slot",
                    [row],
                    prefer="resolution=merge-duplicates,return=minimal",
                )
                print(f"[snapshots] Upsert slot='{slot}' OK.")

    print("Selesai.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
