import math
import os
import sys
import time

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "rosie"))
from region import HAVENWOODS

HOUR_S = 3600.0
DAY_S = 86400.0
ELEVATION_M = 210.0
SEA_LEVEL_HPA = 1016.5
ARCHIVE_LAG_DAYS = 6
FORECAST_PAST_DAYS = 92
FORECAST_DAYS = 16

# Approximate Milwaukee climate normals, mean and diurnal range per month
MONTHLY_MEAN_C = [-5.4, -3.6, 1.8, 7.6, 13.3, 19.0, 22.2, 21.6, 17.6, 10.9, 4.1, -2.3]
MONTHLY_RANGE_C = [7.2, 7.8, 8.3, 9.4, 10.0, 10.0, 9.4, 8.9, 9.4, 9.4, 7.8, 6.7]

OPEN_METEO_VARIABLES = [
    "temperature_2m",
    "relative_humidity_2m",
    "surface_pressure",
    "precipitation",
    "shortwave_radiation",
    "wind_speed_10m",
    "wind_direction_10m",
]

SENSOR_TEMP_MAX_C = 85.0


def saturation_vapour_pressure_kpa(t_c):
    return 0.61094 * np.exp(17.625 * t_c / (t_c + 243.04))


def solar_elevation(t, lat, lon):
    d = np.asarray(t, dtype="float64") / DAY_S - 10957.5
    g = np.radians(357.529 + 0.98560028 * d)
    q = 280.459 + 0.98564736 * d
    ecl_lon = np.radians(q + 1.915 * np.sin(g) + 0.020 * np.sin(2 * g))
    obliquity = np.radians(23.439 - 0.00000036 * d)
    dec = np.arcsin(np.sin(obliquity) * np.sin(ecl_lon))
    ra = np.arctan2(np.cos(obliquity) * np.sin(ecl_lon), np.cos(ecl_lon))
    gmst = np.radians(((18.697374558 + 24.06570982441908 * d) % 24.0) * 15.0)
    ha = gmst + math.radians(lon) - ra
    lat = math.radians(lat)
    return np.arcsin(np.sin(lat) * np.sin(dec) + np.cos(lat) * np.cos(dec) * np.cos(ha))


def _ar1(rng, n, tau_steps, sigma):
    phi = math.exp(-1.0 / tau_steps)
    out = np.empty(n)
    x = rng.normal(0.0, sigma)
    noise = rng.normal(0.0, sigma * math.sqrt(1 - phi * phi), n)
    for i in range(n):
        x = phi * x + noise[i]
        out[i] = x
    return out


def _monthly(table, t):
    month = np.array([time.gmtime(v).tm_mon - 1 + (time.gmtime(v).tm_mday - 15.5) / 30.4 for v in t])
    lo = np.floor(month).astype(int)
    frac = month - lo
    table = np.asarray(table)
    return table[lo % 12] * (1 - frac) + table[(lo + 1) % 12] * frac


def synthetic(times, lat, lon, seed):
    rng = np.random.default_rng(seed)
    n = len(times)
    synoptic = _ar1(rng, n, 60.0, 1.0)
    airmass = _ar1(rng, n, 36.0, 1.0)
    cloud_noise = _ar1(rng, n, 8.0, 1.0)

    pressure_anom = 7.0 * synoptic
    cloud = 1.0 / (1.0 + np.exp(-(-1.3 * synoptic + 0.9 * cloud_noise)))
    elev = solar_elevation(times, lat, lon)
    clear = 1050.0 * np.clip(np.sin(elev), 0, None) ** 1.15
    shortwave = clear * (1.0 - 0.75 * cloud ** 3.4)

    solar_hour = ((times / HOUR_S) + lon / 15.0) % 24.0
    shape = np.cos(2 * math.pi * (solar_hour - 15.0) / 24.0)
    mean = _monthly(MONTHLY_MEAN_C, times) + 3.5 * (0.7 * airmass - 0.3 * synoptic)
    temp = mean + 0.5 * _monthly(MONTHLY_RANGE_C, times) * shape * (1.0 - 0.5 * cloud)

    wet = (cloud > 0.78) & (rng.random(n) < 0.35 * (cloud - 0.78) / 0.22)
    precip = np.where(wet, rng.exponential(1.4, n), 0.0)
    depression = 3.0 + 4.0 * (1.0 - cloud) - 2.5 * wet
    dew = np.minimum(mean - depression + 0.3 * shape, temp)
    rh = np.clip(100.0 * saturation_vapour_pressure_kpa(dew) / saturation_vapour_pressure_kpa(temp), 15.0, 100.0)

    pressure = SEA_LEVEL_HPA * math.exp(-ELEVATION_M / 8434.0) + pressure_anom
    speed = np.clip(3.5 + 1.5 * _ar1(rng, n, 12.0, 1.0) + 1.0 * np.clip(np.sin(elev), 0, None), 0.0, None)
    direction = np.radians(240.0 + 60.0 * _ar1(rng, n, 30.0, 1.0))
    return {
        "temperature_c": temp,
        "humidity_pct": rh,
        "pressure_hpa": pressure,
        "precip_mm": precip,
        "shortwave_wm2": shortwave,
        "wind_u": -speed * np.sin(direction),
        "wind_v": -speed * np.cos(direction),
    }


def _overlay(fields, times, ds):
    src = ds["time"].values.astype("datetime64[s]").astype("float64")
    speed = ds["wind_speed_10m"].values
    direction = np.radians(ds["wind_direction_10m"].values)
    columns = {
        "temperature_c": ds["temperature_2m"].values,
        "humidity_pct": ds["relative_humidity_2m"].values,
        "pressure_hpa": ds["surface_pressure"].values,
        "precip_mm": ds["precipitation"].values,
        "shortwave_wm2": ds["shortwave_radiation"].values,
        "wind_u": -speed * np.sin(direction),
        "wind_v": -speed * np.cos(direction),
    }
    covered = 0
    for name, values in columns.items():
        ok = np.isfinite(values)
        if ok.sum() < 2:
            continue
        inside = (times >= src[ok][0]) & (times <= src[ok][-1])
        fields[name][inside] = np.interp(times[inside], src[ok], values[ok])
        covered = max(covered, int(inside.sum()))
    return covered


def open_meteo(fields, times, region):
    import open_meteo as om
    from datetime import datetime, timezone

    today = time.time()
    first = datetime.fromtimestamp(times[0], timezone.utc).date()
    last = datetime.fromtimestamp(times[-1], timezone.utc).date()
    covered = 0
    archive_end = datetime.fromtimestamp(today - ARCHIVE_LAG_DAYS * DAY_S, timezone.utc).date()
    if first <= archive_end:
        try:
            ds = om.history(first, min(last, archive_end), region=region, variables=OPEN_METEO_VARIABLES)
            covered += _overlay(fields, times, ds)
        except Exception as e:
            print(f"Open-Meteo archive unavailable ({e})")
    if times[-1] >= today - FORECAST_PAST_DAYS * DAY_S and times[0] <= today + FORECAST_DAYS * DAY_S:
        try:
            ds = om.forecast(region=region, variables=OPEN_METEO_VARIABLES, days=FORECAST_DAYS, past_days=FORECAST_PAST_DAYS)
            covered += _overlay(fields, times, ds)
        except Exception as e:
            print(f"Open-Meteo forecast unavailable ({e})")
    return min(covered, len(times))


class Weather(object):
    def __init__(self, start, end, region=HAVENWOODS, seed=0, source="auto"):
        self.region = region
        self.seed = seed
        self.source = source
        self.lat, self.lon = region.center
        self.build(start, end)

    def build(self, start, end):
        first = math.floor(start / HOUR_S) * HOUR_S - DAY_S
        last = math.ceil(end / HOUR_S) * HOUR_S + DAY_S
        self.times = np.arange(first, last + HOUR_S, HOUR_S)
        self.fields = synthetic(self.times, self.lat, self.lon, self.seed + int(first // DAY_S))
        covered = 0
        if self.source != "synthetic":
            covered = open_meteo(self.fields, self.times, self.region)
        print(f"Weather {self.region.name}: {covered}/{len(self.times)} hours from Open-Meteo, rest synthetic climatology")
        self.until = self.times[-1]

    def ensure(self, t):
        if t > self.until - DAY_S:
            self.build(t, t + FORECAST_DAYS * DAY_S)

    def at(self, t):
        return {name: float(np.interp(t, self.times, values)) for name, values in self.fields.items()}


def _ou(state, dt, tau, sigma, rng):
    a = math.exp(-max(dt, 0.0) / tau)
    return state * a + sigma * math.sqrt(1 - a * a) * rng.gauss(0.0, 1.0)


class NodeClimate(object):
    def __init__(self, rng):
        self.canopy = rng.uniform(0.4, 0.95)
        self.temp_bias = rng.gauss(0.0, 0.35)
        self.humidity_bias = rng.gauss(0.0, 1.5)
        self.pressure_bias = rng.gauss(0.0, 0.4)
        self.temp_ou = 0.0
        self.vapour_ou = 0.0
        self.pressure_ou = 0.0
        self.last = None


class Microclimate(object):
    def __init__(self, weather, positions, rng, waves=6):
        self.weather = weather
        self.positions = positions
        self.rng = rng
        self.nodes = {addr: NodeClimate(rng) for addr in positions}
        self.waves = []
        for _ in range(waves):
            wavelength = rng.uniform(300.0, 1500.0)
            heading = rng.uniform(0, 2 * math.pi)
            k = 2 * math.pi / wavelength
            self.waves.append([k * math.cos(heading), k * math.sin(heading), rng.uniform(0.15, 0.35), rng.uniform(0, 2 * math.pi)])
        self.advanced_to = None

    def advance(self, t):
        w = self.weather.at(t)
        if self.advanced_to is not None:
            dt = t - self.advanced_to
            for wave in self.waves:
                wave[3] -= (wave[0] * w["wind_u"] + wave[1] * w["wind_v"]) * dt
        self.advanced_to = t

    def truth(self, addr, t, effects):
        w = self.weather.at(t)
        node = self.nodes[addr]
        x, y = self.positions[addr]
        dt = 60.0 if node.last is None else t - node.last
        node.last = t
        node.temp_ou = _ou(node.temp_ou, dt, 1200.0, 0.3, self.rng)
        node.vapour_ou = _ou(node.vapour_ou, dt, 1800.0, 0.025, self.rng)
        node.pressure_ou = _ou(node.pressure_ou, dt, 600.0, 0.05, self.rng)

        sun = min(max(w["shortwave_wm2"] / 800.0, 0.0), 1.25)
        temp = w["temperature_c"]
        vapour = w["humidity_pct"] / 100.0 * saturation_vapour_pressure_kpa(temp)
        temp += -1.8 * node.canopy * sun + 0.7 * node.canopy * (1.0 - min(4.0 * sun, 1.0))
        temp += sum(a * math.cos(kx * x + ky * y + phase) for kx, ky, a, phase in self.waves)
        temp += node.temp_ou + effects.delta_c(sun)
        vapour *= (1.0 + 0.06 * node.canopy) * (1.0 + node.vapour_ou) * effects.vapour_scale
        saturated = saturation_vapour_pressure_kpa(temp)
        vapour += (0.97 * saturated - vapour) * effects.saturate
        humidity = min(max(100.0 * vapour / saturated, 0.5), 100.0)
        pressure = w["pressure_hpa"] + node.pressure_ou
        return temp, humidity, pressure

    def sensor(self, addr, truth):
        node = self.nodes[addr]
        temp, humidity, pressure = truth
        temp = temp + node.temp_bias + self.rng.gauss(0.0, 0.05)
        humidity = humidity + node.humidity_bias + self.rng.gauss(0.0, 0.3)
        pressure = pressure + node.pressure_bias + self.rng.gauss(0.0, 0.12)
        return min(temp, SENSOR_TEMP_MAX_C), min(max(humidity, 0.0), 100.0), pressure
