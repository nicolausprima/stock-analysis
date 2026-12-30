"""Lightweight Supabase PostgREST client (stdlib only, zero extra deps).

Aktif hanya jika env var SUPABASE_URL dan SUPABASE_SERVICE_ROLE_KEY di-set
(dan TESTING != "true"). Jika tidak, seluruh fungsi menjadi no-op / return None
sehingga mode lokal (SQLite + JSON) tetap berjalan identik.
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from typing import Any
from urllib import error, request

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

_SNAPSHOT_TTL_SEC = 60.0
_snapshot_cache_lock = threading.Lock()
_snapshot_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}


def _get_config() -> tuple[str, str]:
    if os.getenv("TESTING") == "true":
        return "", ""
    url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    return url, key


def is_configured() -> bool:
    url, key = _get_config()
    return bool(url and key)


def sanitize_json(obj: Any) -> Any:
    """Ubah NaN/Infinity menjadi None agar valid JSON bagi PostgREST."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize_json(v) for v in obj]
    return obj


def _http_request(
    method: str,
    path: str,
    payload: Any = None,
    prefer: str = "return=minimal",
    timeout: int = 15,
) -> Any:
    url, key = _get_config()
    if not url or not key:
        return None
    full_url = f"{url}/rest/v1/{path.lstrip('/')}"
    data = None
    headers = {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
        "Prefer": prefer,
    }
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(
            sanitize_json(payload),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")

    req = request.Request(url=full_url, data=data, method=method, headers=headers)
    try:
        with request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            return json.loads(raw) if raw else None
    except error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Supabase HTTP {exc.code} pada {path}: {detail}") from exc


def fetch_snapshot(slot: str = "latest", ttl_sec: float = _SNAPSHOT_TTL_SEC) -> dict[str, Any] | None:
    """Ambil snapshot rekomendasi dari Supabase (dengan cache TTL ringan)."""
    if not is_configured():
        return None
    now = time.monotonic()
    with _snapshot_cache_lock:
        cached = _snapshot_cache.get(slot)
        if cached is not None and (now - cached[0]) < ttl_sec:
            return cached[1]
    try:
        rows = _http_request(
            "GET",
            f"recommendation_snapshots?slot=eq.{slot}&select=payload&limit=1",
            prefer="return=representation",
            timeout=10,
        )
        payload = rows[0].get("payload") if isinstance(rows, list) and rows else None
        result = payload if isinstance(payload, dict) else None
    except Exception as exc:
        print(f"[SUPABASE WARNING] Gagal fetch snapshot '{slot}': {exc}")
        return None

    with _snapshot_cache_lock:
        _snapshot_cache[slot] = (now, result)
    return result


def upsert_snapshot(slot: str, payload: dict[str, Any]) -> bool:
    """Upsert snapshot rekomendasi ke Supabase."""
    if not is_configured() or not isinstance(payload, dict):
        return False
    row = {
        "slot": slot,
        "schema_version": int(payload.get("schema_version") or 2),
        "data_date": payload.get("data_date"),
        "generated_at": payload.get("generated_at"),
        "payload": payload,
    }
    try:
        _http_request(
            "POST",
            "recommendation_snapshots?on_conflict=slot",
            [row],
            prefer="resolution=merge-duplicates,return=minimal",
        )
        with _snapshot_cache_lock:
            _snapshot_cache.pop(slot, None)
        return True
    except Exception as exc:
        print(f"[SUPABASE WARNING] Gagal upsert snapshot '{slot}': {exc}")
        return False


def fetch_signals(limit: int = 5000) -> list[dict[str, Any]] | None:
    """Ambil seluruh baris signals dari Supabase untuk hydrasi SQLite lokal."""
    if not is_configured():
        return None
    try:
        cols = ",".join(SIGNAL_COLUMNS)
        rows = _http_request(
            "GET",
            f"signals?select={cols}&order=created_at.asc&limit={int(limit)}",
            prefer="return=representation",
            timeout=20,
        )
        return rows if isinstance(rows, list) else None
    except Exception as exc:
        print(f"[SUPABASE WARNING] Gagal fetch signals: {exc}")
        return None


def insert_signals_ignore_duplicates(records: list[dict[str, Any]], batch_size: int = 100) -> int:
    """Insert sinyal baru ke Supabase, skip otomatis duplikat harian."""
    if not is_configured() or not records:
        return 0
    uploaded = 0
    for i in range(0, len(records), batch_size):
        chunk = [
            {c: r.get(c) for c in SIGNAL_COLUMNS}
            for r in records[i : i + batch_size]
        ]
        try:
            _http_request(
                "POST",
                "signals",
                chunk,
                prefer="return=minimal,resolution=ignore-duplicates",
            )
            uploaded += len(chunk)
        except Exception as exc:
            print(f"[SUPABASE WARNING] Gagal insert batch signals: {exc}")
    return uploaded
