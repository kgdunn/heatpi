#!/usr/bin/env python3
"""Living room and bedroom for the coming 48 hours: the setpoint evohome will ask, and a forecast of
the room from a two-part model, its heated floor and its air. Standard library only: the dashboard
imports it.

Setpoint: the stored weekly schedule (evohome_logger.py). An override in force now holds until the
schedule's next switch. On the frost rule's zone, a slot below its floor is lifted to the floor when
the forecast falls below its frost limit during the slot, as frost_rule.py will do.

Temperature: per room, a floor (a store of heat: screed over the floor-heating pipes) and the air:
    floor:  C_f dT_f/dt = P u - A h (T_f - T_a) - A U_down (T_f - T_below)
    air:    C_a dT_a/dt = A h (T_f - T_a) - H (T_a - T_out) + G + S sun
u (0-1) is how open the floor loop is: the model plays evohome too, fully open BAND (0.25 K) under the
setpoint, shut BAND over it, in between in proportion, every 15 minutes. (Not the logged readings
under the setpoint: at 0.1 °C they miss the small calls that hold a room at its setpoint.)
Fixed from the house (house.FLOORS): the floor's area A and heat capacity C_f, its U_down to what lies
beneath, and h = 10.8 W/m2K from floor to room (EN 1264). Fitted on the last week: P, the loop's
power while calling (W); H, the room's loss (W/K); C_a, the room's own heat capacity (walls,
furniture; kWh/K); G, steady gains (neighbours, people; W); S, the m2 of open window the sun comes in
through. `sun` is KNMI's sunshine (measured, then forecast) turned onto the facades as balance.py
does, in W/m2 of window, weighted like house.SUN_HOLES. Heat lost to something at a steady
temperature (the ground, a neighbour) cannot be told from a steady gain: it lowers G, not H, so H is
the part that follows outdoors. The fit is least squares on the
room's temperature with the model running freely after a day of warm-up (Nelder-Mead); its rms
error comes with it. The five trade off (a larger loss with larger gains fits about as well), so
read the forecast, not the single numbers. The floor's temperature is never
measured: the model carries it, and for the forecast it is first run with the air held to its
readings, so the floor starts where the past put it.
Readings to 0.1 °C (`temp_fine_c`, the v1 API) are used where they exist, else the 0.5 °C ones.
With under 2 days of data the room is held at its last reading, and `why` says so.

Usage:  python3 rooms.py [--db p1.sqlite]      (prints the fitted models)
"""
import argparse
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from math import exp, log, sqrt
from time import time

import house
from balance import HOURLY, LOCAL, flat_sunshine, on_facade, rows

ZONES = ("Living Room", "Bedroom")
BAND = 0.25                             # K: the forecast calls for heat fully this far under the setpoint
WEEK = 7 * 24 * 60
H_FLOOR = 10.8                          # W/m2K from a heated floor's surface to the room (EN 1264, at ~4 K)
SUBSTEPS = 4                            # per hour: 15-minute steps keep the explicit sum stable
START = {"power_w": 1000.0, "loss_w_per_k": 60.0, "room_kwh_per_k": 2.0, "gain_w": 200.0, "sun_m2": 1.0}
BOUNDS = {"power_w": (50, 6000), "loss_w_per_k": (2, 400), "room_kwh_per_k": (0.2, 20), "gain_w": (-1500, 3000),
          "sun_m2": (0.05, 20)}
_cache = {}                             # (db, zone, hour, hours) -> fit: each room is fitted once an hour


def stored_schedule(db, zone):
    """The zone's newest stored schedule as [(minute of the week, setpoint)]; Monday 00:00 is 0."""
    found = rows(db, "SELECT day, start, setpoint_c FROM schedule WHERE zone = ? AND fetched_utc = "
                     "(SELECT max(fetched_utc) FROM schedule WHERE zone = ?) ORDER BY day, start", zone, zone)
    return [(day * 1440 + int(start[:2]) * 60 + int(start[3:5]), setpoint) for day, start, setpoint in found]


def segments(points, start, hours):
    """[(from, to, setpoint)] of the schedule from `start` (local time) for `hours`."""
    minute = start.weekday() * 1440 + start.hour * 60 + start.minute
    earlier = [setpoint for m, setpoint in points if m <= minute]
    current, since, out = earlier[-1] if earlier else points[-1][1], start, []
    for ahead, setpoint in sorted(((m - minute) % WEEK, setpoint) for m, setpoint in points):
        if 0 < ahead <= hours * 60 and setpoint != current:
            switch = start + timedelta(minutes=ahead)
            out.append((since, switch, current))
            since, current = switch, setpoint
    out.append((since, start + timedelta(hours=hours), current))
    return out


def window_sun(flat, when):
    """W/m2 of window from `flat` (sunshine on a flat surface) at `when`, the facades weighted like
    house.SUN_HOLES. shortcut: every room gets the house's mix of facades; give a room its own in
    house.FLOORS if its fitted window area looks wrong."""
    holes = house.SUN_HOLES
    return sum(hole * on_facade(flat or 0, when, facing) for facing, hole in holes.items()) / sum(holes.values())


def valve(setpoint, air):
    """How open the floor loop is (0-1): evohome's call for heat, in proportion near the setpoint."""
    return min(1.0, max(0.0, (setpoint - air) / (2 * BAND) + 0.5))


def simulate(model, floor_spec, air, floor, inputs, hold=None):
    """Run the two parts hour by hour from (air, floor) over inputs [(T_out, T_below, setpoint, sun)];
    returns [(the air's mean over the hour, floor at its end)]. With `hold` (the air's readings, None
    where missing) the air is put back to its reading at each hour's end, so only the floor is carried."""
    area = floor_spec["area"]
    c_floor, to_room, down = area * floor_spec["kj_per_m2k"] * 1e3, area * H_FLOOR, area * floor_spec["u_down"]
    c_air, dt = model["room_kwh_per_k"] * 3.6e6, 3600 / SUBSTEPS
    out = []
    for k, (t_out, t_below, setpoint, sun) in enumerate(inputs):
        gains, mean = model["gain_w"] + model["sun_m2"] * sun, 0.0
        for _ in range(SUBSTEPS):
            into_air = to_room * (floor - air)
            floor += dt / c_floor * (model["power_w"] * valve(setpoint, air) - into_air - down * (floor - t_below))
            air += dt / c_air * (into_air - model["loss_w_per_k"] * (air - t_out) + gains)
            mean += air / SUBSTEPS
        if hold is not None and hold[k] is not None:
            air = hold[k]
        out.append((mean, floor))
    return out


def fit(floor_spec, start_air, inputs, measured, warmup=24, rounds=300):
    """The five parameters that make the freely running model follow `measured` (the air's hourly
    readings, None where missing) best after `warmup` hours, by Nelder-Mead: a simplex of six trial
    points that reflects, stretches and shrinks towards lower error, moving all parameters at once,
    so it follows the valleys where two trade off (a larger loss with larger gains). It works on
    log(power, loss, room heat capacity, window) and gains/100 W, inside BOUNDS. Returns (model, rms)."""
    keys = list(START)

    def along(centre, far, f):
        """The point f of the way from the centre to `far`: f = -1 reflects, 0.5 contracts."""
        return [c + f * (w - c) for c, w in zip(centre, far)]

    def model_of(x):
        model = {k: (v * 100 if k == "gain_w" else exp(v)) for k, v in zip(keys, x)}
        return {k: min(BOUNDS[k][1], max(BOUNDS[k][0], v)) for k, v in model.items()}

    def rms(x):
        errors = [(sim - seen) ** 2 for (sim, _), seen in zip(
            simulate(model_of(x), floor_spec, start_air, start_air + 2, inputs)[warmup:], measured[warmup:])
            if seen is not None]
        return sqrt(sum(errors) / len(errors)) if errors else float("inf")

    x0 = [START[k] / 100 if k == "gain_w" else log(START[k]) for k in keys]
    simplex = [x0] + [[v + (0.7 if i == j else 0.0) for j, v in enumerate(x0)] for i in range(len(x0))]
    scored = sorted((rms(x), x) for x in simplex)
    for _ in range(rounds):
        (best, _), (worst, xw) = scored[0], scored[-1]
        centre = [sum(x[j] for _, x in scored[:-1]) / (len(scored) - 1) for j in range(len(x0))]
        xr = along(centre, xw, -1.0)
        er = rms(xr)
        if er < best:                                    # better than all: try going further
            xe = along(centre, xw, -2.0)
            ee = rms(xe)
            scored[-1] = (ee, xe) if ee < er else (er, xr)
        elif er < scored[-2][0]:
            scored[-1] = (er, xr)
        else:                                            # contract towards the centre, or shrink to the best
            xc = along(centre, xw, 0.5)
            ec = rms(xc)
            if ec < worst:
                scored[-1] = (ec, xc)
            else:
                xb = scored[0][1]
                scored = [scored[0]] + [(rms(x), x) for x in ([b + 0.5 * (v - b) for b, v in zip(xb, x)]
                                                              for _, x in scored[1:])]
        scored.sort(key=lambda pair: pair[0])
        if scored[-1][0] - scored[0][0] < 1e-4:          # the simplex has settled
            break
    return model_of(scored[0][1]), scored[0][0]


def history(db, zone, since):
    """The zone's hours from `since`: [(hour, T_out, T_below, setpoint, sun, measured air or None)], gaps
    carried; sun in W/m2 of window (window_sun), 0 where KNMI has no value."""
    fine = "temp_fine_c" in {column[1] for column in db.execute("PRAGMA table_info(zones)")}
    temp = "coalesce(temp_fine_c, temp_c)" if fine else "temp_c"       # older tables lack the column
    logged = rows(db, f"SELECT {HOURLY}, zone, avg({temp}), avg(setpoint_c) FROM zones WHERE ts_utc >= ? "
                      "GROUP BY 1, 2", since)
    outdoor = dict(rows(db, f"SELECT {HOURLY}, avg(temp_c) FROM street_consensus WHERE ts_utc >= ? GROUP BY 1", since))
    sunshine = flat_sunshine(db, since)
    own = {hour: (t, setpoint) for hour, z, t, setpoint in logged if z == zone and t is not None}
    basement = {}                                          # the downstairs rooms' mean, by floor area
    for hour, z, t, _ in logged:
        if t is not None and house.ZONES.get(z, ("",))[0] == "basement":
            weighted, area = basement.get(hour, (0.0, 0.0))
            basement[hour] = (weighted + house.ZONES[z][1] * t, area + house.ZONES[z][1])
    if not own or not outdoor:
        return []
    below_is_ground = house.FLOORS[zone]["below"] == "ground"
    out, t_out, t_below, setpoint = [], None, house.GROUND_C, None
    for hour in range(min(own), max(own) + 1):
        t_out = outdoor.get(hour, t_out)
        if not below_is_ground and hour in basement:
            t_below = basement[hour][0] / basement[hour][1]
        measured, setpoint = own.get(hour, (None, setpoint))
        if t_out is not None and setpoint is not None:
            middle = datetime.fromtimestamp(hour * 3600 + 1800, timezone.utc)
            out.append((hour, t_out, t_below, setpoint, window_sun(sunshine.get(hour), middle), measured))
    return out


def forecast(db_path, hours=48, days=7):
    """{zone: {"setpoint", "temp", "floor": {time, value}, "model": {...}}} for ZONES."""
    now = datetime.now(timezone.utc)
    since = (now - timedelta(days=days)).isoformat()
    with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)) as db:
        past = {zone: history(db, zone, since) for zone in ZONES}
        fine = "temp_fine_c" in {column[1] for column in db.execute("PRAGMA table_info(zones)")}
        temp_c = "coalesce(temp_fine_c, temp_c)" if fine else "temp_c"
        issued = rows(db, "SELECT max(issued_utc) FROM forecast")
        weather = rows(db, "SELECT ts_utc, temp_c, rad_wm2 FROM forecast WHERE issued_utc = ? ORDER BY ts_utc",
                       issued[0][0] if issued else None)
        latest = {zone: rows(db, f"SELECT ts_utc, {temp_c}, setpoint_c, zone_mode FROM zones WHERE zone = ? "
                                 "ORDER BY ts_utc DESC LIMIT 1", zone) for zone in ZONES}
        schedules = {zone: stored_schedule(db, zone) for zone in ZONES}
    weather = [(datetime.fromisoformat(ts), temp, rad) for ts, temp, rad in weather]

    def weather_at(start):
        """(°C, W/m2 of window) for the hour from `start`: the temperature forecast nearest its middle,
        and the sunshine of the forecast row at its end (rad_wm2 is the mean of the hour before ts)."""
        def nearest(when):
            return min(weather, key=lambda w: abs(w[0] - when))
        return nearest(start + timedelta(minutes=30))[1], window_sun(nearest(start + timedelta(hours=1))[2],
                                                                     start + timedelta(minutes=30))

    out = {}
    for zone in ZONES:
        result = {"setpoint": {"time": [], "value": []}, "temp": {"time": [], "value": []},
                  "floor": {"time": [], "value": []}, "model": {}}
        out[zone] = result
        if not schedules[zone] or not latest[zone]:
            result["model"]["why"] = "no stored schedule or no room readings yet"
            continue

        # The setpoints: the schedule, an override until the next switch, the frost rule's lift.
        ts, temp_now, setpoint_now, mode = latest[zone][0]
        start = now.astimezone(LOCAL).replace(second=0, microsecond=0)
        plan = segments(schedules[zone], start, hours)
        if mode != "follow_schedule" and setpoint_now is not None:
            plan[0] = (plan[0][0], plan[0][1], setpoint_now)
        rule = house.FROST_RULE
        if zone == rule["zone"] and weather:
            plan = [(a, b, rule["floor"] if setpoint < rule["floor"] and min(
                        (t for w, t, _ in weather if a - timedelta(hours=1) <= w <= b), default=99) < rule["frost"]
                     else setpoint) for a, b, setpoint in plan]
        for a, b, setpoint in plan:
            result["setpoint"]["time"] += [f"{a:%Y-%m-%d %H:%M:%S}", f"{b:%Y-%m-%d %H:%M:%S}"]
            result["setpoint"]["value"] += [setpoint, setpoint]

        # The model: fitted once an hour on the past week, then run from the floor the past left.
        when, end = datetime.fromisoformat(ts).astimezone(LOCAL), start + timedelta(hours=hours)
        hist, spec = past[zone], house.FLOORS[zone]
        measured = [m for *_, m in hist]
        if sum(m is not None for m in measured) < 48 or not weather:
            result["model"]["why"] = ("no weather forecast yet" if weather else None) or \
                f"too few hours to fit ({sum(m is not None for m in measured)}, need 48)"
            result["temp"] = {"time": [f"{when:%Y-%m-%d %H:%M:%S}", f"{end:%Y-%m-%d %H:%M:%S}"],
                              "value": [temp_now, temp_now]}
            continue
        key = (str(db_path), zone, hist[-1][0], len(hist))
        if key not in _cache:
            inputs, first = [row[1:5] for row in hist], next(m for m in measured if m)
            model, error = fit(spec, first, inputs, measured)
            floor_now = simulate(model, spec, first, first + 2, inputs, hold=measured)[-1][1]
            for old in [k for k in _cache if k[:2] == key[:2]]:     # this room's older fits
                del _cache[old]
            _cache[key] = (model, error, floor_now)
        model, error, floor = _cache[key]
        below = hist[-1][2]

        air = temp_now
        for name, value in (("temp", air), ("floor", floor)):
            result[name]["time"].append(f"{when:%Y-%m-%d %H:%M:%S}")
            result[name]["value"].append(round(value, 2))
        while when < end:
            mid = when + timedelta(minutes=30)
            setpoint = next((s for a, b, s in plan if a <= mid < b), plan[-1][2])
            t_out, sun = weather_at(when)
            (air, floor), = simulate(model, spec, air, floor, [(t_out, below, setpoint, sun)])
            when += timedelta(hours=1)
            for name, value in (("temp", air), ("floor", floor)):
                result[name]["time"].append(f"{when:%Y-%m-%d %H:%M:%S}")
                result[name]["value"].append(round(value, 2))
        result["model"].update({k: round(v, {"room_kwh_per_k": 2, "sun_m2": 1}.get(k, 0)) for k, v in model.items()},
                               floor_kwh_per_k=round(spec["area"] * spec["kj_per_m2k"] / 3600, 2),
                               rms_k=round(error, 2), hours=sum(m is not None for m in measured))
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default="p1.sqlite")
    args = parser.parse_args()
    t0 = time()
    for zone, result in forecast(args.db).items():
        m = result["model"]
        if "power_w" not in m:
            print(f"{zone}: {m.get('why')}")
            continue
        floor = result["floor"]["value"]
        print(f"{zone} ({m['hours']} hours, model error {m['rms_k']} K rms):\n"
              f"  floor loop gives {m['power_w']:.0f} W while calling; the room loses {m['loss_w_per_k']:.0f} W/K "
              f"and gains {m['gain_w']:.0f} W steadily, plus sun through {m['sun_m2']} m2 of open window;\n"
              f"  heat stored: room {m['room_kwh_per_k']} kWh/K, floor {m['floor_kwh_per_k']} kWh/K (fixed); "
              f"floor now about {floor[0]:.1f} °C")
    print(f"({time() - t0:.1f} s)")


if __name__ == "__main__":
    main()
