#!/usr/bin/env python3
"""Tiny home dashboard: serves web/ and the logged data as JSON, read-only.

Open http://heatpi.lan:8080 on any device at home. The page draws its plots in
the browser with Plotly from a CDN, so the Pi only sends a few kB of data.

    GET /                      -> web/index.html   (live view; web/balance.html is the heat balance)
    GET /api/<series>?hours=24 -> {"time": [...], "<column>": [...], ...}  (local time)
    GET /api/balance?hours=336 -> the heat balance per day (balance.py)
    GET /api/schedule          -> every zone's newest weekly schedule (web/schedule.html)
    GET /api/forecast          -> forecast outdoor temperature, heat pump and two rooms for 48 h
                                  (balance.forecast, rooms.forecast)

Usage:  python3 dashboard.py [--port 8080]
"""
import argparse
import json
import sqlite3
import subprocess
from contextlib import closing
from datetime import datetime, timedelta, timezone
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import balance
import house
import rooms

HERE = Path(__file__).parent
DB = HERE / "p1.sqlite"
LOCAL = ZoneInfo("Europe/Amsterdam")
MAX_HOURS = 24 * 31

# The only SQL the web can trigger: named, read-only queries. One line per new series.
QUERIES = {
    "zones": "SELECT ts_utc, zone, temp_c, setpoint_c, zone_mode FROM zones WHERE ts_utc >= ? ORDER BY ts_utc",
    "room": "SELECT ts_utc, temp_c, rh FROM room WHERE ts_utc >= ? ORDER BY ts_utc",
    "power": "SELECT substr(ts_utc, 1, 16) || ':00+00:00' AS ts_utc, avg(power_w) AS total_w, "
             "avg(power_l1_w) AS l1_w FROM p1 WHERE ts_utc >= ? GROUP BY 1 ORDER BY 1",  # 1-min means
    "outdoor": "SELECT ts_utc, temp_c FROM street_consensus WHERE ts_utc >= ? ORDER BY ts_utc",
    "knmi": "SELECT ts_utc, temp_c FROM knmi_temp WHERE ts_utc >= ? ORDER BY ts_utc",
    "loudness": "SELECT ts_utc, mean FROM loudness WHERE ts_utc >= ? ORDER BY ts_utc",  # 1-min means
    "tado": "SELECT ts_utc, room AS zone, temp_c, setpoint_c, mode, window_open, next_change_utc, next_setpoint_c "
            "FROM tado WHERE ts_utc >= ? ORDER BY ts_utc",
    # RIVM's calibrated PM2.5 of each street sensor (hourly means, as timely as the raw values)
    "pm25": "SELECT ts_utc, sensor, value FROM street_air WHERE quantity = 'pm25_kal' AND ts_utc >= ? ORDER BY ts_utc",
}


def series(name, hours):
    """Query result as columns, with UTC timestamps turned into local wall-clock time."""
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    with closing(sqlite3.connect(f"file:{DB}?mode=ro", uri=True)) as db:
        cursor = db.execute(QUERIES[name], (since,))
        names = [d[0] for d in cursor.description]
        rows = cursor.fetchall()
    data = {n: list(col) for n, col in zip(names, zip(*rows))} if rows else {n: [] for n in names}
    data["time"] = [datetime.fromisoformat(t).astimezone(LOCAL).strftime("%Y-%m-%d %H:%M:%S")
                    for t in data.pop("ts_utc")]
    return data


def energy(hours):
    """Heat-pump circuit (L1) energy in kWh since local midnight, per minute; back to 0 at 00:00.
    Each row of the "power" query is a 1-minute mean, so it adds watts / 60 / 1000 kWh. Summing
    starts at the midnight before the window, so the first, partly shown day is right too."""
    start = datetime.now(timezone.utc) - timedelta(hours=hours)
    midnight = start.astimezone(LOCAL).replace(hour=0, minute=0, second=0, microsecond=0)
    with closing(sqlite3.connect(f"file:{DB}?mode=ro", uri=True)) as db:
        rows = db.execute(QUERIES["power"], (midnight.astimezone(timezone.utc).isoformat(),)).fetchall()
    out, day, kwh = {"time": [], "kwh": []}, None, 0.0
    for ts, _, l1_w in rows:
        local = datetime.fromisoformat(ts).astimezone(LOCAL)
        if local.date() != day:
            day, kwh = local.date(), 0.0
        kwh += (l1_w or 0) / 60 / 1000
        if local >= start:
            out["time"].append(local.strftime("%Y-%m-%d %H:%M:%S"))
            out["kwh"].append(round(kwh, 3))
    return out


GAS_KWH_PER_M3 = 8.79      # Dutch natural gas, lower heating value (31.65 MJ/m3)


def bnb_gas(hours):
    """The home above's gas per hour, from its own P1 meter (table p1_bnb), as kW of fuel: the hour's
    last meter reading minus the hour before's, x 8.79 kWh/m3. Hourly, because a meter reports its gas
    only every 5 minutes or once an hour. It covers the boiler's heating and hot water (and any gas
    cooking). Columns: time (local, the hour's start) and kw."""
    since = (datetime.now(timezone.utc) - timedelta(hours=hours + 1)).isoformat()
    with closing(sqlite3.connect(f"file:{DB}?mode=ro", uri=True)) as db:
        rows = db.execute("SELECT substr(ts_utc, 1, 13), max(gas_m3) FROM p1_bnb WHERE ts_utc >= ? "
                          "AND gas_m3 IS NOT NULL GROUP BY 1 ORDER BY 1", (since,)).fetchall()
    out = {"time": [], "kw": []}
    for (before, m3_before), (hour, m3) in zip(rows, rows[1:]):
        start = datetime.fromisoformat(hour + ":00+00:00")
        if start - datetime.fromisoformat(before + ":00+00:00") == timedelta(hours=1):   # a gap: no rate
            out["time"].append(start.astimezone(LOCAL).strftime("%Y-%m-%d %H:%M:%S"))
            out["kw"].append(round((m3 - m3_before) * GAS_KWH_PER_M3, 3))
    return out


def bnb_gas_energy(hours):
    """The home above's gas in kWh of fuel since local midnight, every 10 minutes; back to 0 at 00:00,
    like `energy` for the heat pump. Each day counts from the meter reading in force at its midnight;
    summing starts at the midnight before the window, so the first, partly shown day is right too."""
    start = datetime.now(timezone.utc) - timedelta(hours=hours)
    midnight = start.astimezone(LOCAL).replace(hour=0, minute=0, second=0, microsecond=0)
    with closing(sqlite3.connect(f"file:{DB}?mode=ro", uri=True)) as db:
        rows = db.execute("SELECT substr(ts_utc, 1, 15), max(gas_m3) FROM p1_bnb WHERE ts_utc >= ? "
                          "AND gas_m3 IS NOT NULL GROUP BY 1 ORDER BY 1",
                          ((midnight - timedelta(hours=1)).astimezone(timezone.utc).isoformat(),)).fetchall()
    out, day, base, last = {"time": [], "kwh": []}, None, None, None
    for bucket, m3 in rows:
        local = datetime.fromisoformat(bucket + "0:00+00:00").astimezone(LOCAL)     # the 10 minutes' start
        if local.date() != day:
            day, base = local.date(), last if last is not None else m3   # the reading in force at midnight
        last = m3
        if local >= start:
            out["time"].append(local.strftime("%Y-%m-%d %H:%M:%S"))
            out["kwh"].append(round((m3 - base) * GAS_KWH_PER_M3, 3))
    return out


DAYS = ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY")
TADO_DAYS = {**{day: [i] for i, day in enumerate(DAYS)}, "MONDAY_TO_FRIDAY": [0, 1, 2, 3, 4],
             "MONDAY_TO_SUNDAY": list(range(7))}     # tado's day types: one day, weekdays, or every day


def schedule(hours):
    """Every room's newest stored weekly schedule as switchpoints, in columns: zone, day (0 = Monday),
    start ("HH:MM", local), setpoint_c (None: heating off), when it was read (local time) and source.
    evohome's zones come from `schedule` (read every 6 hours), the home above from `tado_schedule`
    (read once a day; tado gives blocks, whose starts are the switchpoints).
    `hours` is not used: a schedule has no time window."""
    with closing(sqlite3.connect(f"file:{DB}?mode=ro", uri=True)) as db:
        rows = [(*row, "evohome") for row in db.execute(
            "SELECT zone, day, start, setpoint_c, fetched_utc FROM schedule s WHERE fetched_utc = "
            "(SELECT max(fetched_utc) FROM schedule WHERE zone = s.zone)")]
        try:
            tado = db.execute("SELECT room, raw, fetched_utc FROM tado_schedule t WHERE fetched_utc = (SELECT "
                              "max(fetched_utc) FROM tado_schedule WHERE room = t.room AND raw NOT LIKE '{\"error\"%')"
                              ).fetchall()
        except sqlite3.OperationalError:              # no tado_schedule table yet
            tado = []
    for room, raw, fetched in tado:
        for block in json.loads(raw).get("schedule", []):
            setting = block.get("setting") or {}
            value = (setting.get("temperature") or {}).get("value") if setting.get("power") == "ON" else None
            days = TADO_DAYS.get(block.get("dayType"), [])
            rows += [(room, day, block["start"], value, fetched, "tado") for day in days]
    rows.sort(key=lambda r: (r[5], r[0], r[1], r[2]))
    names = ("zone", "day", "start", "setpoint_c", "read", "source")
    data = {n: list(col) for n, col in zip(names, zip(*rows))} if rows else {n: [] for n in names}
    data["read"] = [datetime.fromisoformat(t).astimezone(LOCAL).strftime("%Y-%m-%d %H:%M") for t in data["read"]]
    return data


# Series built in Python rather than in one query.
COMPUTED = {"energy": energy, "balance": lambda hours: balance.daily(DB, hours), "schedule": schedule,
            "bnb_gas": bnb_gas, "bnb_gas_energy": bnb_gas_energy,
            "forecast": lambda hours: {**balance.forecast(DB), "rooms": rooms.forecast(DB)},   # the coming 48 h
            "day_ahead": lambda hours: balance.day_ahead(DB, hours),        # each day's forecast, made at its midnight
            "prices": lambda hours: {**house.PRICES, "gas_kwh_per_m3": GAS_KWH_PER_M3}}


PYTHON = ("dashboard.py", "balance.py", "house.py", "rooms.py")   # the server's own code: a change needs a restart


def git(*args):
    return subprocess.run(["git", "-C", str(HERE), *args], capture_output=True, text=True, timeout=5,
                          check=True).stdout


try:
    STARTED = git("rev-parse", "HEAD").strip()        # the commit this server process started on
except (OSError, subprocess.SubprocessError):
    STARTED = None


def version():
    """The checkout's git commit: short hash, time (Unix seconds) and message, asked on every call, so
    it is right straight after update.sh. `stale` lists the server's own files changed since it
    started: the web pages are new, but the server still runs older code until it is restarted."""
    try:
        out = git("log", "-1", "--format=%h%n%ct%n%s").split("\n")
        info = {"commit": out[0], "time": int(out[1]), "subject": out[2]}
        if STARTED:
            info["stale"] = git("diff", "--name-only", STARTED, "HEAD", "--", *PYTHON).split()
        return info
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):  # no git, or not a checkout
        return {}


class Handler(SimpleHTTPRequestHandler):
    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/api/version":
            return self.send_json(version())
        if not url.path.startswith("/api/"):
            return super().do_GET()              # static files from web/
        name = url.path.removeprefix("/api/")
        if name not in QUERIES and name not in COMPUTED:
            return self.send_error(404, f"Unknown series; try one of {sorted([*QUERIES, *COMPUTED])}")
        try:
            hours = min(float(parse_qs(url.query).get("hours", ["24"])[0]), MAX_HOURS)
            data = COMPUTED[name](hours) if name in COMPUTED else series(name, hours)
        except ValueError:
            return self.send_error(400, "hours must be a number")
        except sqlite3.OperationalError as e:    # e.g. a table that isn't logged yet
            return self.send_error(503, str(e))
        self.send_json(data)

    def send_json(self, data):
        body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):                # keep the journal quiet
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    handler = partial(Handler, directory=str(HERE / "web"))
    with ThreadingHTTPServer(("", args.port), handler) as server:
        print(f"Dashboard on http://heatpi.lan:{args.port}")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nStopped.")


if __name__ == "__main__":
    main()
