"""Data-access helpers for the fleet dashboard.

Split out of src/dashboard.py so the query / shaping logic can be unit
tested without Streamlit (or pandas): everything here is stdlib-only and
returns plain dicts/lists. The dashboard wraps these in DataFrames.
"""

from __future__ import annotations

import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
from src.models import FLEET


def query_rows(sql: str, params: tuple = (), db_path=None) -> list[dict]:
    """Run a read-only query, returning rows as dicts ([] if no DB yet)."""
    path = Path(db_path) if db_path is not None else config.DB_PATH
    if not path.exists():
        return []
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    con.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in con.execute(sql, params)]
    finally:
        con.close()


def load_recent_rows(device_id: str, minutes: int, db_path=None,
                     now: datetime | None = None) -> list[dict]:
    """Latest readings for one device inside the chart window, oldest first.

    Each row's ``ts`` is parsed to an aware datetime; rows older than the
    window are dropped.
    """
    rows = query_rows(
        """SELECT ts, temperature_c, humidity_pct, power_w, vibration_g, is_anomaly
           FROM readings WHERE device_id = ? ORDER BY ts DESC LIMIT 3000""",
        (device_id,), db_path=db_path)
    if not rows:
        return rows
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(minutes=minutes)
    recent = []
    for row in rows:
        row["ts"] = datetime.fromisoformat(row["ts"])
        if row["ts"] >= cutoff:
            recent.append(row)
    recent.sort(key=lambda r: r["ts"])
    return recent


def gauge_range(metric: str, values) -> list:
    """Sensible gauge bounds for a metric from its observed values.

    Pads the observed span by 20% on each side; the lower bound is floored
    at 0 for every metric except temperature (which can go below zero).
    ``None`` values (metrics a device does not report) are ignored.
    """
    observed = [v for v in values if v is not None]
    lo, hi = min(observed), max(observed)
    pad = max((hi - lo) * 0.2, 1e-6)
    return [max(0, lo - pad) if metric != "temperature_c" else lo - pad,
            hi + pad]


def health_status(age_seconds: float, has_recent_alert: bool,
                  gap_threshold: float) -> str:
    """One device's health label from its silence age and recent alerts."""
    if age_seconds > gap_threshold:
        return "🔴 offline"
    if has_recent_alert:
        return "🟡 anomaly"
    return "🟢 ok"


def device_health_rows(db_path=None, now: datetime | None = None,
                       fleet=FLEET) -> list[dict]:
    """Health table rows for every fleet device, in fleet order."""
    now = now or datetime.now(timezone.utc)
    # Stored timestamps are ISO-8601 (processor.now_iso), so the 5-minute
    # cutoff must be ISO too: comparing against SQLite's datetime('now')
    # string ("YYYY-MM-DD HH:MM:SS") sorts 'T' after ' ' and would count
    # every alert from earlier today as recent.
    alert_cutoff = (now - timedelta(minutes=5)).isoformat()
    gap_threshold = config.GAP_MULTIPLIER * config.TICK_INTERVAL_SEC
    rows = []
    for device in fleet:
        last = query_rows(
            "SELECT ts FROM readings WHERE device_id = ? "
            "ORDER BY ts DESC LIMIT 1", (device.device_id,), db_path=db_path)
        if not last:
            rows.append({"device": device.device_id, "status": "⚪ no data",
                         "last seen": "—"})
            continue
        age = (now - datetime.fromisoformat(last[0]["ts"])).total_seconds()
        recent_alert = query_rows(
            "SELECT 1 AS hit FROM alerts WHERE device_id = ? AND ts >= ? LIMIT 1",
            (device.device_id, alert_cutoff), db_path=db_path)
        rows.append({
            "device": device.device_id,
            "status": health_status(age, bool(recent_alert), gap_threshold),
            "last seen": f"{age:.0f}s ago",
        })
    return rows
