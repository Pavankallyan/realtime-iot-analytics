"""Unit tests for the dashboard data helpers (src/dashboard_data.py).

Stdlib-only, like the rest of the suite: a temp SQLite DB seeded with the
processor's own schema, and a fixed ``now`` so window/health boundaries are
deterministic. No Streamlit, no pandas, no sockets.
"""

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

import config
from src.dashboard_data import (device_health_rows, gauge_range, health_status,
                                load_recent_rows, query_rows)
from src.models import FLEET
from src.processor import SCHEMA

NOW = datetime(2026, 12, 17, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture()
def db_path(tmp_path):
    path = tmp_path / "iot.db"
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    con.commit()
    con.close()
    return path


def _insert(db_path, sql, params):
    con = sqlite3.connect(db_path)
    con.execute(sql, params)
    con.commit()
    con.close()


def _reading(db_path, device_id, seconds_ago, **metrics):
    ts = (NOW - timedelta(seconds=seconds_ago)).isoformat()
    _insert(db_path,
            "INSERT INTO readings(device_id, ts, temperature_c, humidity_pct, "
            "power_w, vibration_g, is_anomaly) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (device_id, ts, metrics.get("temperature_c"),
             metrics.get("humidity_pct"), metrics.get("power_w"),
             metrics.get("vibration_g"), metrics.get("is_anomaly", 0)))


def _alert(db_path, device_id, seconds_ago):
    ts = (NOW - timedelta(seconds=seconds_ago)).isoformat()
    _insert(db_path,
            "INSERT INTO alerts(ts, device_id, kind, message) VALUES (?, ?, ?, ?)",
            (ts, device_id, "zscore", "spike"))


# -- query_rows ---------------------------------------------------------------

def test_query_rows_missing_db_returns_empty(tmp_path):
    assert query_rows("SELECT 1", db_path=tmp_path / "nope.db") == []


def test_query_rows_returns_dicts(db_path):
    _reading(db_path, "kitchen-plug", 5, power_w=60.0)
    rows = query_rows("SELECT device_id, power_w FROM readings", db_path=db_path)
    assert rows == [{"device_id": "kitchen-plug", "power_w": 60.0}]


def test_query_rows_binds_params(db_path):
    _reading(db_path, "kitchen-plug", 5, power_w=60.0)
    _reading(db_path, "washer-plug", 5, power_w=25.0)
    rows = query_rows("SELECT power_w FROM readings WHERE device_id = ?",
                      ("washer-plug",), db_path=db_path)
    assert rows == [{"power_w": 25.0}]


# -- load_recent_rows -----------------------------------------------------------

def test_load_recent_rows_window_and_order(db_path):
    for ago in (900, 300, 60, 10):  # 15 min ago is outside a 10-min window
        _reading(db_path, "living-room-thermostat", ago, temperature_c=22.0)
    rows = load_recent_rows("living-room-thermostat", 10,
                            db_path=db_path, now=NOW)
    assert [r["ts"] for r in rows] == [NOW - timedelta(seconds=s)
                                       for s in (300, 60, 10)]


def test_load_recent_rows_parses_timestamps(db_path):
    _reading(db_path, "living-room-thermostat", 5, temperature_c=22.5,
             humidity_pct=45.0, is_anomaly=1)
    (row,) = load_recent_rows("living-room-thermostat", 10,
                              db_path=db_path, now=NOW)
    assert row["ts"] == NOW - timedelta(seconds=5)
    assert row["temperature_c"] == 22.5
    assert row["is_anomaly"] == 1


def test_load_recent_rows_other_device_and_empty(db_path):
    _reading(db_path, "kitchen-plug", 5, power_w=60.0)
    assert load_recent_rows("washer-plug", 10, db_path=db_path, now=NOW) == []


# -- gauge_range ----------------------------------------------------------------

def test_gauge_range_pads_span_by_twenty_percent():
    assert gauge_range("temperature_c", [20.0, 25.0]) == [19.0, 26.0]


def test_gauge_range_floors_non_temperature_at_zero():
    assert gauge_range("power_w", [0.1, 10.0]) == [0, pytest.approx(11.98)]


def test_gauge_range_temperature_can_go_below_zero():
    lo, hi = gauge_range("temperature_c", [-5.0, 5.0])
    assert lo == pytest.approx(-7.0)
    assert hi == pytest.approx(7.0)


def test_gauge_range_ignores_none_and_flat_series():
    assert gauge_range("humidity_pct", [None, 45.0, None]) == \
        [pytest.approx(45.0 - 1e-6), pytest.approx(45.0 + 1e-6)]


# -- health_status ----------------------------------------------------------------

def test_health_status_precedence():
    gap = config.GAP_MULTIPLIER * config.TICK_INTERVAL_SEC
    assert health_status(gap + 1, True, gap) == "🔴 offline"
    assert health_status(1, True, gap) == "🟡 anomaly"
    assert health_status(1, False, gap) == "🟢 ok"
    assert health_status(gap, False, gap) == "🟢 ok"  # boundary is not offline


# -- device_health_rows -------------------------------------------------------------

def test_device_health_rows_no_data(db_path):
    rows = device_health_rows(db_path=db_path, now=NOW)
    assert [r["device"] for r in rows] == [d.device_id for d in FLEET]
    assert all(r["status"] == "⚪ no data" and r["last seen"] == "—"
               for r in rows)


def test_device_health_rows_ok_anomaly_offline(db_path):
    _reading(db_path, "living-room-thermostat", 1, temperature_c=22.0)
    _reading(db_path, "kitchen-plug", 1, power_w=60.0)
    _alert(db_path, "kitchen-plug", 120)          # inside 5 minutes
    _reading(db_path, "washer-plug", 3600, power_w=25.0)  # silent an hour
    by_device = {r["device"]: r
                 for r in device_health_rows(db_path=db_path, now=NOW)}
    assert by_device["living-room-thermostat"]["status"] == "🟢 ok"
    assert by_device["living-room-thermostat"]["last seen"] == "1s ago"
    assert by_device["kitchen-plug"]["status"] == "🟡 anomaly"
    assert by_device["washer-plug"]["status"] == "🔴 offline"


def test_device_health_rows_old_alert_is_not_recent(db_path):
    # Regression: an alert from hours earlier the same day must not mark the
    # device as anomalous (ISO ts vs SQLite datetime('now') string compare).
    _reading(db_path, "bedroom-thermostat", 1, temperature_c=21.0)
    _alert(db_path, "bedroom-thermostat", 3 * 3600)
    by_device = {r["device"]: r
                 for r in device_health_rows(db_path=db_path, now=NOW)}
    assert by_device["bedroom-thermostat"]["status"] == "🟢 ok"
