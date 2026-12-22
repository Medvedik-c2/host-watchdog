"""Host watchdog: собирает CPU/RAM/disk/температуры/uptime, пишет историю в SQLite,
алертит при превышении порогов.

Примеры:
    python watchdog.py                # цикл раз в 5 минут
    python watchdog.py --once         # один замер и выход
    python watchdog.py --history 20   # показать последние 20 замеров
"""
from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import psutil

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "watchdog.db"
LOG_PATH = BASE_DIR / "watchdog.log"
ALERTS_LOG_PATH = BASE_DIR / "alerts.log"

log = logging.getLogger("watchdog")


# --------------------------------------------------------------------------- #
# Пороги и метрики
# --------------------------------------------------------------------------- #
@dataclass
class Thresholds:
    cpu: float = 85.0   # %
    ram: float = 90.0   # %
    disk: float = 90.0  # % занятости любого физического диска
    temp: float = 80.0  # °C для любого датчика


@dataclass
class Metrics:
    ts: str
    epoch: float
    cpu: float
    ram: float
    disk: float
    temp: float | None
    uptime_sec: int
    disks: dict[str, float] = field(default_factory=dict)
    temps: dict[str, float] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# Сбор данных
# --------------------------------------------------------------------------- #
def read_temperatures() -> dict[str, float]:
    """Температуры в °C: {имя датчика: градусы}.

    Linux/BSD — psutil.sensors_temperatures(); Windows — ACPI thermal zones через CIM.
    Если датчиков нет (ВМ, нет прав) — пустой словарь.
    """
    temps: dict[str, float] = {}

    sensors_fn = getattr(psutil, "sensors_temperatures", None)
    if sensors_fn is not None:  # Linux / BSD
        try:
            for group, entries in sensors_fn().items():
                for entry in entries:
                    if entry.current:
                        name = f"{group}:{entry.label or entry.index}"
                        temps[name] = round(float(entry.current), 1)
        except Exception as exc:  # noqa: BLE001
            log.debug("sensors_temperatures() failed: %s", exc)
        return temps

    if sys.platform == "win32":
        cmd = (
            "Get-CimInstance -Namespace root/wmi -ClassName MSAcpi_ThermalZoneTemperature "
            "| Select-Object InstanceName,CurrentTemperature | ConvertTo-Json -Compress"
        )
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", cmd],
                capture_output=True, text=True, timeout=25, check=False,
            )
            if proc.stdout.strip():
                data = json.loads(proc.stdout)
                items = data if isinstance(data, list) else [data]
                for item in items:
                    raw = item.get("CurrentTemperature")
                    name = item.get("InstanceName") or "acpi"
                    if raw:
                        # ACPI отдаёт децикельвины
                        temps[name] = round(raw / 10.0 - 273.15, 1)
        except Exception as exc:  # noqa: BLE001
            log.debug("Windows ACPI temperature read failed: %s", exc)

    return temps


def read_disks() -> dict[str, float]:
    """Занятость физических дисков в %: {точка монтирования: процент}."""
    disks: dict[str, float] = {}
    for part in psutil.disk_partitions(all=False):
        opts = (part.opts or "").lower()
        if "cdrom" in opts or not part.fstype:
            continue
        try:
            disks[part.mountpoint] = round(psutil.disk_usage(part.mountpoint).percent, 1)
        except (PermissionError, OSError) as exc:
            log.debug("disk_usage(%s) failed: %s", part.mountpoint, exc)
    return disks


def collect() -> Metrics:
    """Один замер состояния хоста."""
    disks = read_disks()
    temps = read_temperatures()
    now = time.time()
    return Metrics(
        ts=datetime.now().astimezone().isoformat(timespec="seconds"),
        epoch=now,
        cpu=round(psutil.cpu_percent(interval=1.0), 1),
        ram=round(psutil.virtual_memory().percent, 1),
        disk=max(disks.values(), default=0.0),
        temp=max(temps.values(), default=None),
        uptime_sec=int(now - psutil.boot_time()),
        disks=disks,
        temps=temps,
    )


# --------------------------------------------------------------------------- #
# Пороги / алерты
# --------------------------------------------------------------------------- #
def check_thresholds(m: Metrics, th: Thresholds) -> dict[str, str]:
    """Вернёт {ключ нарушения: человекочитаемое сообщение}."""
    breaches: dict[str, str] = {}

    if m.cpu > th.cpu:
        breaches["cpu"] = f"CPU {m.cpu:.1f}% > {th.cpu:g}%"
    if m.ram > th.ram:
        breaches["ram"] = f"RAM {m.ram:.1f}% > {th.ram:g}%"
    for mount, used in m.disks.items():
        if used > th.disk:
            breaches[f"disk:{mount}"] = f"DISK {mount} {used:.1f}% > {th.disk:g}%"
    for name, value in m.temps.items():
        if value > th.temp:
            breaches[f"temp:{name}"] = f"TEMP {name} {value:.1f}C > {th.temp:g}C"

    return breaches


class AlertTracker:
    """Помнит активные нарушения: сообщает только о новых и о восстановлении."""

    def __init__(self) -> None:
        self.active: set[str] = set()

    def update(self, breaches: dict[str, str]) -> list[str]:
        messages: list[str] = []
        for key in sorted(set(breaches) - self.active):
            messages.append(f"ALERT {breaches[key]}")
        for key in sorted(self.active - set(breaches)):
            messages.append(f"RECOVERED {key}")
        self.active = set(breaches)
        return messages


def emit_alert(message: str) -> None:
    """Алерт в консоль/основной лог и отдельный alerts.log."""
    log.warning(message)
    line = f"{datetime.now().astimezone().isoformat(timespec='seconds')} {message}"
    try:
        with open(ALERTS_LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError as exc:
        log.debug("cannot write alerts.log: %s", exc)


# --------------------------------------------------------------------------- #
# SQLite
# --------------------------------------------------------------------------- #
SCHEMA = """
CREATE TABLE IF NOT EXISTS metrics (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT    NOT NULL,
    epoch      REAL    NOT NULL,
    cpu        REAL,
    ram        REAL,
    disk       REAL,
    temp       REAL,
    uptime_sec INTEGER,
    disks_json TEXT,
    temps_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_metrics_epoch ON metrics(epoch);
"""


def connect(db_path: Path | str) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.executescript(SCHEMA)
    return conn


def save_metrics(conn: sqlite3.Connection, m: Metrics) -> None:
    conn.execute(
        "INSERT INTO metrics (ts, epoch, cpu, ram, disk, temp, uptime_sec, disks_json, temps_json)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            m.ts, m.epoch, m.cpu, m.ram, m.disk, m.temp, m.uptime_sec,
            json.dumps(m.disks, ensure_ascii=False),
            json.dumps(m.temps, ensure_ascii=False),
        ),
    )
    conn.commit()


def _row_to_metrics(row: sqlite3.Row) -> Metrics:
    return Metrics(
        ts=row["ts"],
        epoch=row["epoch"],
        cpu=row["cpu"],
        ram=row["ram"],
        disk=row["disk"],
        temp=row["temp"],
        uptime_sec=row["uptime_sec"],
        disks=json.loads(row["disks_json"] or "{}"),
        temps=json.loads(row["temps_json"] or "{}"),
    )


def fetch_recent(conn: sqlite3.Connection, limit: int = 10) -> list[Metrics]:
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM metrics ORDER BY epoch DESC LIMIT ?", (limit,)
    ).fetchall()
    return [_row_to_metrics(r) for r in rows]


def format_uptime(seconds: int) -> str:
    days, rem = divmod(int(seconds), 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    return f"{days}d {hours:02d}h {minutes:02d}m"


def print_history(db_path: Path, limit: int) -> None:
    conn = connect(db_path)
    try:
        rows = fetch_recent(conn, limit)
    finally:
        conn.close()

    if not rows:
        print("История пуста.")
        return

    print(f"{'ts':<27} {'CPU%':>6} {'RAM%':>6} {'DISK%':>6} {'TEMP':>7}  UPTIME")
    for m in reversed(rows):
        temp = f"{m.temp:.1f}C" if m.temp is not None else "-"
        print(
            f"{m.ts:<27} {m.cpu:>6.1f} {m.ram:>6.1f} {m.disk:>6.1f} {temp:>7}  "
            f"{format_uptime(m.uptime_sec)}"
        )


# --------------------------------------------------------------------------- #
# Запуск
# --------------------------------------------------------------------------- #
def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.FileHandler(LOG_PATH, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Host watchdog: метрики хоста в SQLite + алерты")
    parser.add_argument("--interval", type=int, default=300, help="интервал опроса, сек (по умолчанию 300)")
    parser.add_argument("--db", default=str(DB_PATH), help="путь к SQLite-файлу")
    parser.add_argument("--cpu", type=float, default=Thresholds.cpu, help="порог CPU, %%")
    parser.add_argument("--ram", type=float, default=Thresholds.ram, help="порог RAM, %%")
    parser.add_argument("--disk", type=float, default=Thresholds.disk, help="порог занятости диска, %%")
    parser.add_argument("--temp", type=float, default=Thresholds.temp, help="порог температуры, °C")
    parser.add_argument("--once", action="store_true", help="сделать один замер и выйти")
    parser.add_argument("--history", type=int, metavar="N", help="показать последние N замеров и выйти")
    return parser.parse_args(argv)


def run(args: argparse.Namespace) -> int:
    db_path = Path(args.db)
    if args.history is not None:
        print_history(db_path, args.history)
        return 0

    setup_logging()
    thresholds = Thresholds(cpu=args.cpu, ram=args.ram, disk=args.disk, temp=args.temp)
    conn = connect(db_path)
    tracker = AlertTracker()
    log.info(
        "watchdog start: interval=%ss db=%s thresholds(cpu=%g ram=%g disk=%g temp=%g)",
        args.interval, db_path, thresholds.cpu, thresholds.ram, thresholds.disk, thresholds.temp,
    )

    try:
        while True:
            started = time.monotonic()
            try:
                m = collect()
                save_metrics(conn, m)
                for message in tracker.update(check_thresholds(m, thresholds)):
                    emit_alert(message)
                log.info(
                    "cpu=%.1f%% ram=%.1f%% disk=%.1f%% temp=%s uptime=%s",
                    m.cpu, m.ram, m.disk,
                    f"{m.temp:.1f}C" if m.temp is not None else "n/a",
                    format_uptime(m.uptime_sec),
                )
            except Exception:  # noqa: BLE001 — сбой одного цикла не должен ронять watchdog
                log.exception("cycle failed")
                if args.once:
                    return 1

            if args.once:
                break
            time.sleep(max(0.0, args.interval - (time.monotonic() - started)))
    except KeyboardInterrupt:
        log.info("watchdog stopped by user")
    finally:
        conn.close()

    return 0


def main(argv: list[str] | None = None) -> int:
    return run(parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
