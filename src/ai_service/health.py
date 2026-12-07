"""Lightweight SQLite-backed provider health and cooldown circuit breaker.

Tracks definitive provider-level rejections (401/402/403/429) without altering
fail-closed project admission or retrying ambiguous 5xx/timeout outcomes.
"""
from __future__ import annotations

import math
import os
import sqlite3
import time
from email.utils import parsedate_to_datetime
from typing import Any

DEFAULT_COOLDOWN_SECONDS: dict[str, int] = {
    'billing_exhausted': 1800,
    'rate_limited': 900,
    'auth_rejected': 1800,
}

MAX_COOLDOWN_SECONDS = 21600


def classify_rejection_cooldown(http_status: int | None) -> str | None:
    if http_status == 402:
        return 'billing_exhausted'
    if http_status == 429:
        return 'rate_limited'
    if http_status in {401, 403}:
        return 'auth_rejected'
    return None


def parse_retry_after_seconds(headers: dict[str, str] | None, *, now: float | None = None) -> int | None:
    if not isinstance(headers, dict):
        return None
    raw = headers.get('retry-after')
    if raw is None:
        for key, value in headers.items():
            if isinstance(key, str) and key.lower() == 'retry-after':
                raw = value
                break
    if not isinstance(raw, str):
        return None
    trimmed = raw.strip()
    if not trimmed:
        return None
    if trimmed.isascii() and trimmed.isdigit():
        parsed = int(trimmed)
        if parsed >= 1:
            return min(parsed, MAX_COOLDOWN_SECONDS)
        return None
    try:
        dt = parsedate_to_datetime(trimmed)
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    now_ts = time.time() if now is None else now
    delta = int((dt.timestamp() - now_ts) + 0.999999)
    if delta < 1:
        return None
    return min(delta, MAX_COOLDOWN_SECONDS)


def initialize_provider_health(db: sqlite3.Connection) -> None:
    db.execute('''
        CREATE TABLE IF NOT EXISTS provider_health (
            provider TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            reason TEXT,
            http_status INTEGER,
            cooldown_until REAL NOT NULL,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL
        )
    ''')


def _resolve_cooldown_seconds(
    *,
    reason: str,
    retry_after_seconds: int | None = None,
    consecutive_failures: int = 1,
    env: dict[str, str] | None = None,
) -> int:
    if isinstance(retry_after_seconds, int) and not isinstance(retry_after_seconds, bool) and retry_after_seconds >= 1:
        return min(retry_after_seconds, MAX_COOLDOWN_SECONDS)
    source = os.environ if env is None else env
    raw_override = source.get('PROVIDER_COOLDOWN_SECONDS')
    base = DEFAULT_COOLDOWN_SECONDS.get(reason, 900)
    if isinstance(raw_override, str) and raw_override.strip():
        try:
            parsed = float(raw_override.strip())
            if math.isfinite(parsed) and parsed >= 1:
                base = min(MAX_COOLDOWN_SECONDS, int(parsed))
        except (ValueError, OverflowError):
            # Ignore invalid or non-finite env overrides and keep the default cooldown.
            base = DEFAULT_COOLDOWN_SECONDS.get(reason, 900)
    multiplier = min(4, 2 ** max(0, consecutive_failures - 1))
    return min(MAX_COOLDOWN_SECONDS, base * multiplier)


def _format_row(row: sqlite3.Row, now_ts: float) -> dict[str, Any]:
    cooling_down = row['status'] == 'cooldown' and float(row['cooldown_until']) > now_ts
    return {
        'provider': row['provider'],
        'status': 'cooldown' if cooling_down else 'healthy',
        'cooling_down': cooling_down,
        'reason': (row['reason'] or 'unavailable') if cooling_down else None,
        'http_status': row['http_status'],
        'cooldown_until': float(row['cooldown_until']) if cooling_down else 0.0,
        'consecutive_failures': int(row['consecutive_failures']),
        'updated_at': float(row['updated_at']),
    }


def get_provider_health(db: sqlite3.Connection, provider: str, *, now: float | None = None) -> dict[str, Any]:
    now_ts = time.time() if now is None else now
    row = db.execute(
        'SELECT provider,status,reason,http_status,cooldown_until,consecutive_failures,updated_at '
        'FROM provider_health WHERE provider=?',
        (provider,),
    ).fetchone()
    if row is None:
        return {
            'provider': provider,
            'status': 'healthy',
            'cooling_down': False,
            'reason': None,
            'http_status': None,
            'cooldown_until': 0.0,
            'consecutive_failures': 0,
            'updated_at': None,
        }
    return _format_row(row, now_ts)


def record_provider_failure(
    db: sqlite3.Connection,
    provider: str,
    *,
    reason: str | None,
    http_status: int | None = None,
    retry_after_seconds: int | None = None,
    now: float | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    if not reason:
        return None
    now_ts = time.time() if now is None else now
    existing = db.execute(
        'SELECT consecutive_failures FROM provider_health WHERE provider=?',
        (provider,),
    ).fetchone()
    failures = (int(existing['consecutive_failures']) if existing is not None else 0) + 1
    duration = _resolve_cooldown_seconds(
        reason=reason,
        retry_after_seconds=retry_after_seconds,
        consecutive_failures=failures,
        env=env,
    )
    cooldown_until = now_ts + duration
    db.execute(
        '''
        INSERT INTO provider_health(provider,status,reason,http_status,cooldown_until,consecutive_failures,updated_at)
        VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(provider) DO UPDATE SET
            status=excluded.status,
            reason=excluded.reason,
            http_status=excluded.http_status,
            cooldown_until=excluded.cooldown_until,
            consecutive_failures=excluded.consecutive_failures,
            updated_at=excluded.updated_at
        ''',
        (provider, 'cooldown', reason, http_status, cooldown_until, failures, now_ts),
    )
    return get_provider_health(db, provider, now=now_ts)


def record_provider_success(db: sqlite3.Connection, provider: str, *, now: float | None = None) -> None:
    now_ts = time.time() if now is None else now
    db.execute(
        '''
        INSERT INTO provider_health(provider,status,reason,http_status,cooldown_until,consecutive_failures,updated_at)
        VALUES(?,'healthy',NULL,NULL,0,0,?)
        ON CONFLICT(provider) DO UPDATE SET
            status='healthy',
            reason=NULL,
            http_status=NULL,
            cooldown_until=0,
            consecutive_failures=0,
            updated_at=excluded.updated_at
        ''',
        (provider, now_ts),
    )


def list_provider_health(db: sqlite3.Connection, *, now: float | None = None) -> list[dict[str, Any]]:
    now_ts = time.time() if now is None else now
    rows = db.execute(
        'SELECT provider,status,reason,http_status,cooldown_until,consecutive_failures,updated_at '
        'FROM provider_health ORDER BY provider ASC'
    ).fetchall()
    return [_format_row(row, now_ts) for row in rows]
