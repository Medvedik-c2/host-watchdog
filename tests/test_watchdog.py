"""Тесты watchdog: SQLite round-trip, пороги, дедупликация алертов."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import watchdog  # noqa: E402


def make_metrics(cpu=10.0, ram=20.0, disk=30.0, temp=40.0, disks=None, temps=None):
    return watchdog.Metrics(
        ts="2026-01-01T00:00:00+03:00",
        epoch=1767222000.0,
        cpu=cpu,
        ram=ram,
        disk=disk,
        temp=temp,
        uptime_sec=90061,
        disks=disks if disks is not None else {"C:\\": disk},
        temps=temps if temps is not None else {"TZ01": temp},
    )


def test_save_and_fetch_roundtrip(tmp_path):
    conn = watchdog.connect(tmp_path / "t.db")
    m = make_metrics(cpu=42.5, ram=55.0, disk=77.7, temp=51.2, disks={"C:\\": 77.7, "I:\\": 12.3})
    watchdog.save_metrics(conn, m)
    rows = watchdog.fetch_recent(conn, 5)
    conn.close()

    assert len(rows) == 1
    got = rows[0]
    assert got.cpu == 42.5
    assert got.ram == 55.0
    assert got.disk == 77.7
    assert got.temp == 51.2
    assert got.uptime_sec == 90061
    assert got.disks == {"C:\\": 77.7, "I:\\": 12.3}
    assert got.temps == {"TZ01": 51.2}


def test_fetch_recent_limits_and_order(tmp_path):
    conn = watchdog.connect(tmp_path / "t.db")
    for i in range(3):
        m = make_metrics(cpu=float(i))
        m.epoch = 1000.0 + i
        watchdog.save_metrics(conn, m)
    rows = watchdog.fetch_recent(conn, 2)
    conn.close()

    assert [r.cpu for r in rows] == [2.0, 1.0]  # свежие сначала


def test_check_thresholds_all_ok():
    breaches = watchdog.check_thresholds(make_metrics(), watchdog.Thresholds())
    assert breaches == {}


def test_check_thresholds_detects_each_metric():
    th = watchdog.Thresholds(cpu=80, ram=80, disk=80, temp=70)
    m = make_metrics(
        cpu=90.0, ram=91.0, disk=95.0, temp=85.0,
        disks={"C:\\": 95.0, "I:\\": 50.0},
        temps={"TZ01": 85.0, "TZ02": 40.0},
    )
    breaches = watchdog.check_thresholds(m, th)

    assert set(breaches) == {"cpu", "ram", "disk:C:\\", "temp:TZ01"}
    assert "CPU 90.0% > 80%" == breaches["cpu"]
    assert "RAM 91.0% > 80%" == breaches["ram"]
    assert "DISK C:\\ 95.0% > 80%" == breaches["disk:C:\\"]
    assert "TEMP TZ01 85.0C > 70C" == breaches["temp:TZ01"]


def test_check_thresholds_without_temp():
    m = make_metrics(temp=None, temps={})
    assert watchdog.check_thresholds(m, watchdog.Thresholds()) == {}


def test_alert_tracker_dedup_and_recovery():
    tracker = watchdog.AlertTracker()

    first = tracker.update({"cpu": "CPU 95.0% > 85%"})
    assert first == ["ALERT CPU 95.0% > 85%"]

    # то же нарушение — повторно не алертим
    assert tracker.update({"cpu": "CPU 95.0% > 85%"}) == []

    # добавилось новое — алертим только новое
    assert tracker.update({"cpu": "CPU 95.0% > 85%", "ram": "RAM 99.0% > 90%"}) == [
        "ALERT RAM 99.0% > 90%"
    ]

    # cpu восстановился — сообщаем
    assert tracker.update({"ram": "RAM 99.0% > 90%"}) == ["RECOVERED cpu"]

    # всё хорошо
    assert tracker.update({}) == ["RECOVERED ram"]
    assert tracker.active == set()


def test_format_uptime():
    assert watchdog.format_uptime(90061) == "1d 01h 01m"
    assert watchdog.format_uptime(59) == "0d 00h 00m"


def test_parse_args_defaults():
    args = watchdog.parse_args([])
    assert args.interval == 300
    assert args.once is False
    assert args.history is None
    assert args.cpu == 85.0 and args.ram == 90.0 and args.disk == 90.0 and args.temp == 80.0
