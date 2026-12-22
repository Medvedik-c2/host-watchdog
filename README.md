# Host Watchdog

Раз в 5 минут (настраивается) снимает метрики хоста — CPU, RAM, занятость дисков, температуры, uptime — пишет историю в SQLite и пишет алерт при превышении порогов.

## Установка

```powershell
python -m pip install -r requirements.txt
```

## Запуск

```powershell
python watchdog.py                # цикл, замер каждые 300 сек (5 мин)
python watchdog.py --interval 600 # замер каждые 10 мин
python watchdog.py --once         # один замер и выход
python watchdog.py --history 20   # последние 20 замеров таблицей
```

Пороги по умолчанию: CPU > 85%, RAM > 90%, любой диск > 90%, любой датчик температуры > 80 °C. Меняются флагами:

```powershell
python watchdog.py --cpu 90 --ram 95 --disk 92 --temp 75
```

Путь к базе: `--db D:\path\watchdog.db` (по умолчанию `watchdog.db` рядом со скриптом).

## Куда что пишется

| Файл | Содержимое |
|------|------------|
| `watchdog.db` | таблица `metrics`: `ts, epoch, cpu, ram, disk, temp, uptime_sec, disks_json, temps_json` |
| `watchdog.log` | журнал циклов и событий |
| `alerts.log` | только алерты и восстановления (`ALERT ...` / `RECOVERED ...`) |

Алерты печатаются в консоль, дублируются в `watchdog.log` и `alerts.log`. Повторно по одному и тому же нарушению не спамит: сообщение выдаётся при появлении проблемы и один раз при восстановлении.

## Температуры

- Windows: ACPI thermal zones через CIM (`MSAcpi_ThermalZoneTemperature`), если прошивка их отдаёт; иначе `temp` будет пустым (`-`), остальное работает.
- Linux: `psutil.sensors_temperatures()`.

## Автозапуск в Windows

Планировщик задач → «Создать задачу»:

- Триггер: «При запуске компьютера»
- Действие: `python.exe`, аргументы `"I:\Projects\Host Watchdog\watchdog.py"`, «Рабочая папка»: `I:\Projects\Host Watchdog`
- Галочка «Выполнять независимо от регистрации пользователя», если нужно работать без входа в систему.

## Тесты

```powershell
python -m pytest -q
```
