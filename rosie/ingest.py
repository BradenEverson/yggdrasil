import argparse
import os
import sys
import time
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import websocket

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "jetson"))
from hub_stream import decode_frame

DEFAULT_STORE = Path(__file__).resolve().parent / "store"
FLUSH_ROWS = 5000
FLUSH_SECONDS = 60.0
MAX_BACKOFF_S = 30.0

BASE_COLUMNS = ["time", "node", "via", "rssi", "snr", "temperature_c", "humidity_pct", "pressure_hpa"]
DERIVED_COLUMNS = ["dew_point_c", "vpd_kpa", "abs_humidity_gm3"]


def f_to_c(f):
    return (f - 32.0) * 5.0 / 9.0


def saturation_vapour_pressure_kpa(t_c):
    return 0.61094 * np.exp(17.625 * t_c / (t_c + 243.04))


def add_derived(df):
    if "temperature_c" not in df or "humidity_pct" not in df:
        return df
    t = df["temperature_c"].astype("float64")
    rh = df["humidity_pct"].astype("float64").clip(upper=100.0).where(lambda v: v > 0.0)
    es = saturation_vapour_pressure_kpa(t)
    e = es * rh / 100.0
    gamma = np.log(rh / 100.0) + 17.625 * t / (t + 243.04)
    df["dew_point_c"] = (243.04 * gamma / (17.625 - gamma)).round(3)
    df["vpd_kpa"] = (es - e).round(4)
    df["abs_humidity_gm3"] = (2166.74 * e / (t + 273.15)).round(3)
    return df


def to_row(record):
    readings = dict(record["readings"])
    row = {
        "time": record["time"],
        "node": record["node"],
        "via": record["via"],
        "rssi": record["rssi"],
        "snr": record["snr"],
    }
    temperature_f = readings.pop("temperature_f", None)
    row["temperature_c"] = None if temperature_f is None else round(f_to_c(temperature_f), 3)
    row.update(readings)
    return row


def to_frame(rows):
    df = pd.DataFrame(rows)
    for column in BASE_COLUMNS:
        if column not in df:
            df[column] = np.nan
    df["time"] = pd.to_datetime(df["time"], unit="s", utc=True)
    df["node"] = df["node"].astype("int16")
    df["via"] = df["via"].astype("int16")
    for column in df.columns.difference(["time", "node", "via"]):
        df[column] = pd.to_numeric(df[column], errors="coerce").astype("float64")
    df = add_derived(df)
    extras = sorted(df.columns.difference(BASE_COLUMNS + DERIVED_COLUMNS))
    return df[BASE_COLUMNS + [c for c in DERIVED_COLUMNS if c in df] + extras]


class Store(object):
    def __init__(self, root=DEFAULT_STORE, flush_rows=FLUSH_ROWS, flush_seconds=FLUSH_SECONDS):
        self.root = Path(root)
        self.flush_rows = flush_rows
        self.flush_seconds = flush_seconds
        self.rows = []
        self.last_flush = time.monotonic()
        self.total = 0

    def add(self, records):
        self.rows.extend(to_row(r) for r in records)
        if self.due():
            self.flush()

    def due(self):
        if not self.rows:
            return False
        return len(self.rows) >= self.flush_rows or time.monotonic() - self.last_flush >= self.flush_seconds

    def flush(self):
        self.last_flush = time.monotonic()
        if not self.rows:
            return
        df = to_frame(self.rows)
        self.rows = []
        stamp = f"{time.time_ns()}-{os.getpid()}"
        for day, part in df.groupby(df["time"].dt.strftime("%Y-%m-%d"), sort=True):
            directory = self.root / f"date={day}"
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f"{stamp}.parquet"
            tmp = path.with_suffix(".tmp")
            part.to_parquet(tmp, index=False)
            os.replace(tmp, path)
        self.total += len(df)
        print(f"Stored {len(df)} readings ({self.total} this session)", flush=True)


def _day(value):
    if value is None:
        return None
    return _timestamp(value).date()


def _timestamp(value):
    ts = pd.Timestamp(value)
    return ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")


def load(store=DEFAULT_STORE, start=None, end=None, nodes=None):
    root = Path(store)
    first, last = _day(start), _day(end)
    files = []
    for directory in sorted(root.glob("date=*")):
        day = date.fromisoformat(directory.name.split("=", 1)[1])
        if first is not None and day < first:
            continue
        if last is not None and day > last:
            continue
        files.extend(sorted(directory.glob("*.parquet")))
    if not files:
        return pd.DataFrame(columns=BASE_COLUMNS + DERIVED_COLUMNS)

    df = pd.concat((pd.read_parquet(f) for f in files), ignore_index=True)
    if start is not None:
        df = df[df["time"] >= _timestamp(start)]
    if end is not None:
        df = df[df["time"] < _timestamp(end)]
    if nodes is not None:
        df = df[df["node"].isin(list(nodes))]
    return df.drop_duplicates().sort_values(["time", "node"], kind="stable").reset_index(drop=True)


def run(url, store):
    backoff = 1.0
    while True:
        try:
            ws = websocket.create_connection(url, timeout=10)
        except (OSError, websocket.WebSocketException) as e:
            print(f"Can't reach {url} ({e}); retrying in {backoff:.0f}s", flush=True)
            store.flush()
            time.sleep(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF_S)
            continue

        print(f"Listening on {url}, storing to {store.root}", flush=True)
        backoff = 1.0
        ws.settimeout(max(1.0, store.flush_seconds))
        try:
            while True:
                try:
                    frame = ws.recv()
                except websocket.WebSocketTimeoutException:
                    store.flush()
                    continue
                if isinstance(frame, str):
                    frame = frame.encode()
                try:
                    records = decode_frame(frame)
                except ValueError as e:
                    print(f"Skipping bad frame ({len(frame)} bytes): {e}", flush=True)
                    continue
                store.add(records)
        except (OSError, websocket.WebSocketException) as e:
            print(f"Connection lost ({e}); reconnecting", flush=True)
            store.flush()
        finally:
            ws.close()


def main():
    parser = argparse.ArgumentParser(description="Store relay readings as daily Parquet files (Celsius)")
    parser.add_argument("url", help="Relay ROSIE endpoint, e.g. ws://localhost:6767/rosie")
    parser.add_argument("--store", default=str(DEFAULT_STORE), help="Directory to write the Parquet store to")
    parser.add_argument("--flush-rows", type=int, default=FLUSH_ROWS, help="Write once this many readings are buffered")
    parser.add_argument("--flush-seconds", type=float, default=FLUSH_SECONDS, help="Write at least this often")
    args = parser.parse_args()

    store = Store(args.store, args.flush_rows, args.flush_seconds)
    try:
        run(args.url, store)
    except KeyboardInterrupt:
        pass
    finally:
        store.flush()


if __name__ == "__main__":
    main()
