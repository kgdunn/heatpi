#!/usr/bin/env python3
"""Log the heat pump's own energy figures from the myVAILLANT cloud, hour by hour, and its state.

Energy: per device, operation mode (heating, hot water) and hour, as Vaillant's controller counts
it: electricity used, heat made, environmental yield (Wh). The same figures as the counters on the
controller's display, so COP per hour no longer needs the "counters:" notes by hand. Each run
re-reads the last day: Vaillant fills its hours late. State: each run, the outdoor temperature,
flow temperature and water pressure, and the whole state as Vaillant sends it (`raw`, JSON).

Needs the heat pump visible in the myVAILLANT app (an internet gateway, e.g. sensoNET VR 921), and
myPyllant (the library behind Home Assistant's myVAILLANT integration) in its own venv, so the
packages in .venv (evohome, the frost rule) never change under it:
    python3 -m venv ~/vaillant-venv && ~/vaillant-venv/bin/pip install myPyllant
The app's login in ~/.vaillant (chmod 600): line 1 the e-mail, line 2 the password.

Usage:  ~/vaillant-venv/bin/python vaillant_logger.py --once     # print what the account sees, write nothing
        ~/vaillant-venv/bin/python vaillant_logger.py            # cron: 50 * * * *
"""
import argparse
import asyncio
import json
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp
from myPyllant.api import MyPyllantAPI
from myPyllant.enums import DeviceDataBucketResolution

LOGIN = Path.home() / ".vaillant"
FIRST_DAYS = 7                    # the first run reads this far back
REREAD = timedelta(days=1)        # later runs re-read the last day: Vaillant fills its hours late


async def read(user, password, since):
    """[(system, [(device, [DeviceData with hourly buckets])])] from `since` (UTC) to now.
    shortcut: logs in at every run (24 a day); keep the token between runs if Vaillant objects."""
    out = []
    async with MyPyllantAPI(user, password, "vaillant", "netherlands") as api:
        async for system in api.get_systems():
            devices = []
            for device in system.devices:
                data = [d async for d in api.get_data_by_device(device, DeviceDataBucketResolution.HOUR, since,
                                                                    datetime.now(timezone.utc))]
                devices.append((device, data))
            out.append((system, devices))
    return out


def energy_rows(systems):
    """(hour_utc, device, mode, energy, Wh) for every filled hourly bucket."""
    for _, devices in systems:
        for device, data in devices:
            for d in data:
                for bucket in d.data:
                    if bucket.value is not None:
                        yield (bucket.start_date.astimezone(timezone.utc).isoformat(), device.name_display,
                               d.operation_mode, d.energy_type or d.value_type, bucket.value)


def state_row(system, ts):
    """(ts_utc, outdoor °C, flow °C of the first circuit, water pressure bar, raw state JSON)."""
    flow = next((c.current_circuit_flow_temperature for c in system.circuits), None)
    return (ts, system.outdoor_temperature, flow, system.water_pressure,
            json.dumps(system.state, default=str, separators=(",", ":")))


def show(systems, rows):
    """--once: the systems and devices the account sees, and the last day's energy and COP."""
    for system, devices in systems:
        print(f"System {system.system_name}: outdoor {system.outdoor_temperature} °C, "
              f"water {system.water_pressure} bar, flow {[c.current_circuit_flow_temperature for c in system.circuits]} °C")
        for device, data in devices:
            kinds = sorted({(d.operation_mode, d.energy_type or d.value_type) for d in data})
            print(f"  {device.name_display} ({device.product_name or device.device_type}): {kinds or 'no energy data'}")
    since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    total = defaultdict(float)
    for hour, device, mode, energy, wh in rows:
        if hour >= since:
            total[(device, mode, energy)] += wh / 1000
    print("Last 24 h, kWh:")
    for (device, mode, energy), kwh in sorted(total.items()):
        print(f"  {device:20.20} {mode:20.20} {energy:28.28} {kwh:7.2f}")
    for device, mode in sorted({(d, m) for d, m, _ in total}):
        made, used = total.get((device, mode, "HEAT_GENERATED")), total.get((device, mode, "CONSUMED_ELECTRICAL_ENERGY"))
        if made and used:
            print(f"  COP {device} {mode}: {made / used:.2f}")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--once", action="store_true", help="print what the account sees, write nothing")
    parser.add_argument("--db", default="p1.sqlite")
    args = parser.parse_args()
    if not LOGIN.exists():
        raise SystemExit(f"Put the myVAILLANT e-mail (line 1) and password (line 2) in {LOGIN}, chmod 600")
    user, password = (line.strip() for line in LOGIN.read_text().split("\n")[:2])

    now = datetime.now(timezone.utc)
    since = now - REREAD
    db = None
    if not args.once:
        db = sqlite3.connect(args.db, timeout=30)
        db.execute("CREATE TABLE IF NOT EXISTS vaillant_energy (hour_utc TEXT, device TEXT, mode TEXT, energy TEXT, "
                   "wh REAL, PRIMARY KEY (hour_utc, device, mode, energy))")
        db.execute("CREATE TABLE IF NOT EXISTS vaillant_state (ts_utc TEXT PRIMARY KEY, outdoor_c REAL, flow_c REAL, "
                   "pressure_bar REAL, raw TEXT)")
        last = db.execute("SELECT max(hour_utc) FROM vaillant_energy").fetchone()[0]
        since = datetime.fromisoformat(last) - REREAD if last else now - timedelta(days=FIRST_DAYS)
    try:
        systems = asyncio.run(read(user, password, since))
    except (ConnectionError, aiohttp.ClientError, TimeoutError) as e:   # login refused, quota, network
        raise SystemExit(f"myVAILLANT: {type(e).__name__}: {e}") from None
    if not systems:
        raise SystemExit("The account shows no system. Does the myVAILLANT app show the heat pump? "
                         "It needs an internet gateway (sensoNET VR 921).")
    rows = list(energy_rows(systems))
    if args.once:
        return show(systems, rows)
    ts = now.replace(second=0, microsecond=0).isoformat()
    with db:
        db.executemany("INSERT OR REPLACE INTO vaillant_energy VALUES (?, ?, ?, ?, ?)", rows)
        db.executemany("INSERT OR IGNORE INTO vaillant_state VALUES (?, ?, ?, ?, ?)",
                       [state_row(system, ts) for system, _ in systems])
    print(f"{ts} vaillant: {len(rows)} hourly values since {since:%Y-%m-%d %H:%M} UTC")


if __name__ == "__main__":
    main()
