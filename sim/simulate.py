import argparse
import contextlib
import csv
import io
import json
import math
import os
import random
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "jetson"))
sys.path.insert(0, os.path.join(HERE, "..", "rosie"))

import jetson_hub
from region import HAVENWOODS

from events import Events, Projection, parse_time
from mesh import Config, Mesh, noise_floor_dbm, path_loss_db
from weather import SENSOR_TEMP_MAX_C, Microclimate, Weather

ENV_PERIOD_S = 60.0
SUMMARY_PERIOD_S = 15 * 60.0
WET_FOLIAGE_DB = 2.0
TRUTH_FIELDS = ["timestamp", "node_address", "temperature_c", "humidity_pct", "pressure_hpa", "events"]


def load_nodes(path):
    with open(path) as f:
        raw = json.load(f)
    if isinstance(raw, dict) and "nodes" in raw:
        raw = raw["nodes"]
    if isinstance(raw, dict):
        entries = [(k, v) for k, v in raw.items()]
    else:
        entries = []
        for item in raw:
            if isinstance(item, dict):
                key = next(k for k in ("id", "node", "address") if k in item)
                entries.append((item[key], item))
            else:
                entries.append((item[0], item[1:]))

    nodes = {}
    for key, where in entries:
        addr = int(key)
        if isinstance(where, dict):
            lon, lat = where.get("lon", where.get("longitude")), where.get("lat", where.get("latitude"))
        else:
            lon, lat = where
        if not 0 <= addr <= 0xFE:
            raise ValueError(f"node id {addr} must be 0-254")
        if addr in nodes:
            raise ValueError(f"node id {addr} listed twice")
        nodes[addr] = (float(lon), float(lat))
    if not nodes:
        raise ValueError(f"{path} lists no nodes")
    return nodes


class SimHub(jetson_hub.Hub):
    def __init__(self, log, stream, quiet=False):
        self.trace = False
        self.log = log
        self.stream = stream
        self.quiet = quiet
        self.last_rssi = None
        self.last_snr = None
        self.now = 0.0

    def receive(self, origin, from_addr, dest, broadcast, body, rssi, snr, now):
        self.last_rssi = rssi
        self.last_snr = snr
        self.now = now
        if self.quiet:
            with contextlib.redirect_stdout(io.StringIO()):
                self.on_packet(origin, from_addr, dest, broadcast, body)
        else:
            self.on_packet(origin, from_addr, dest, broadcast, body)

    def make_record(self, origin, from_addr, readings, age_s):
        return jetson_hub.make_record(origin, from_addr, readings, age_s, self.last_rssi, self.last_snr, self.now)


class Simulation(object):
    def __init__(self, args, nodes):
        self.args = args
        self.start = args.start
        self.rng = random.Random(args.seed)
        self.nodes = nodes

        hub_lon, hub_lat = args.hub if args.hub else (
            sum(p[0] for p in nodes.values()) / len(nodes),
            sum(p[1] for p in nodes.values()) / len(nodes),
        )
        self.projection = Projection(*HAVENWOODS.center)
        self.positions = {addr: self.projection.xy(lon, lat) for addr, (lon, lat) in nodes.items()}
        self.hub_xy = self.projection.xy(hub_lon, hub_lat)

        self.events = Events.load(args.events, self.projection)
        self.weather = Weather(self.start, args.end or self.start + 16 * 86400, seed=args.seed, source=args.weather)
        self.climate = Microclimate(self.weather, self.positions, self.rng)
        self.effects = {}
        self.destroyed = set()

        self.stream = None
        self.log = None
        if args.ws is not None:
            self.stream = jetson_hub.WebSocketStream(args.ws, args.batch_seconds)
            print(f"Streaming readings to {args.ws} every {args.batch_seconds:g} simulated s")
        else:
            self.log = jetson_hub.CsvLog(args.csv)
            print(f"Logging to {os.path.abspath(args.csv)}")
        self.hub = SimHub(self.log, self.stream, quiet=args.quiet)

        self.truth = None
        if args.truth:
            needs_header = not os.path.exists(args.truth) or os.path.getsize(args.truth) == 0
            self.truth_file = open(args.truth, "a", newline="")
            self.truth = csv.DictWriter(self.truth_file, fieldnames=TRUTH_FIELDS)
            if needs_header:
                self.truth.writeheader()

        config = Config(
            spreading_factor=args.sf,
            coding_rate=args.cr,
            preamble=args.preamble,
            tx_power_dbm=args.power,
            bandwidth_hz=args.bw,
            period_ms=args.period_ms,
            sample_ms=args.sample_ms,
            radio_wake_ms=args.radio_wake_ms,
            beacon_periods=args.beacon_periods,
            noise_floor_dbm=noise_floor_dbm(args.bw),
            fading_db=args.fading_db,
            seed=args.seed,
            collisions=not args.no_collisions,
        )
        self.mesh = Mesh(config, self.on_sample, self.on_packet, self.on_status)
        self.hub_index = self.mesh.add_hub(args.address, 0, jetson_hub.ROOT_BEACON_MS, args.max_children, int(self.start // 60))
        self.index = {}
        for addr in sorted(nodes):
            if addr == args.address:
                raise ValueError(f"node id {addr} collides with the hub address")
            boot_ms = int(self.rng.uniform(0.0, args.boot_spread) * 1000)
            self.index[addr] = self.mesh.add_node(addr, boot_ms, self.rng.gauss(0.0, args.drift_ppm))
        self.place_radios()

    def place_radios(self):
        radios = [(self.hub_index, self.hub_xy, self.args.hub_gain_db)]
        radios += [(self.index[a], self.positions[a], 0.0) for a in sorted(self.index)]
        for i, (a, pa, ga) in enumerate(radios):
            for b, pb, gb in radios[i + 1:]:
                d = math.hypot(pa[0] - pb[0], pa[1] - pb[1])
                shadow = self.rng.gauss(0.0, self.args.shadowing_db)
                self.mesh.set_loss(a, b, path_loss_db(d, self.args.path_loss_exponent) + shadow - ga - gb)

    def when(self, at_ms):
        return self.start + at_ms / 1000.0

    def stamp(self, t):
        return datetime.fromtimestamp(t).isoformat(timespec="seconds")

    def effects_at(self, addr, t):
        w = self.weather.at(t)
        x, y = self.positions[addr]
        return self.events.effects(x, y, t, w["wind_u"], w["wind_v"])

    def on_sample(self, addr, at_ms):
        t = self.when(at_ms)
        if addr in self.destroyed:
            return None
        effects = self.effects_at(addr, t)
        truth = self.climate.truth(addr, t, effects)
        if truth[0] > SENSOR_TEMP_MAX_C:
            return None
        if self.truth is not None:
            self.truth.writerow({
                "timestamp": self.stamp(t),
                "node_address": addr,
                "temperature_c": round(truth[0], 3),
                "humidity_pct": round(truth[1], 3),
                "pressure_hpa": round(truth[2], 3),
                "events": effects.label(),
            })
        temp, humidity, pressure = self.climate.sensor(addr, truth)
        return temp, pressure * 100.0, humidity

    def on_packet(self, origin, from_addr, dest, broadcast, body, rssi, snr, at_ms):
        self.hub.receive(origin, from_addr, dest, broadcast, body, rssi, snr, self.when(at_ms))

    def on_status(self, addr, event, a, b, at_ms):
        if self.args.quiet and event not in ("joined", "lost_root"):
            return
        stamp = self.stamp(self.when(at_ms))
        if event == "joined":
            print(f"[{stamp}] Node {addr} joined via {a} ({b} hops)")
        elif event == "lost_root":
            print(f"[{stamp}] Node {addr} lost its root")
        elif event == "neighbor_lost":
            print(f"[{stamp}] Node {addr} lost neighbor {a}")
        elif event == "measure_failed":
            print(f"[{stamp}] Node {addr} measure failed")
        elif event == "send_failed":
            print(f"[{stamp}] Node {addr} could not queue {a} samples")
        elif event == "booted" and self.args.verbose:
            print(f"[{stamp}] Node {addr} booted")
        elif event == "queued" and self.args.verbose:
            print(f"[{stamp}] Node {addr} queued {a} samples in {b} bytes")

    def update_environment(self, t):
        self.weather.ensure(t)
        self.climate.advance(t)
        w = self.weather.at(t)
        wet = WET_FOLIAGE_DB * min(w["precip_mm"] / 2.0, 1.0)
        for addr, index in self.index.items():
            if addr in self.destroyed:
                continue
            effects = self.effects_at(addr, t)
            self.mesh.set_attenuation(index, wet + effects.attenuation_db)
            if effects.fire > 0.0:
                peak = w["temperature_c"] + effects.delta_c(min(w["shortwave_wm2"] / 800.0, 1.25))
                if peak > SENSOR_TEMP_MAX_C:
                    self.destroyed.add(addr)
                    self.mesh.set_alive(index, False)
                    print(f"[{self.stamp(t)}] Node {addr} destroyed by {effects.label()}")

    def summary(self, t):
        joined = 0
        neighbors = []
        for addr, index in self.index.items():
            info = self.mesh.node_info(index)
            if info is not None and info[0] is not None:
                joined += 1
            if info is not None:
                neighbors.append(info[2])
        alive = len(self.index) - len(self.destroyed)
        counts = "  ".join(f"{k}={v}" for k, v in self.mesh.counters().items())
        w = self.weather.at(t)
        mean = sum(neighbors) / len(neighbors) if neighbors else 0.0
        print(f"[{self.stamp(t)}] {joined}/{alive} alive nodes joined, {len(self.destroyed)} destroyed, {mean:.1f} neighbors each  "
              f"air {w['temperature_c']:.1f} C {w['humidity_pct']:.0f}%  frames {counts}")

    def run(self):
        args = self.args
        end = args.end
        step_s = 1.0 if 0 < args.speed <= 60 else ENV_PERIOD_S
        sim_t = 0.0
        next_env = 0.0
        next_flush = args.batch_seconds
        next_summary = 0.0
        real_start = time.monotonic()

        print(f"Simulating {len(self.index)} nodes from {self.stamp(self.start)}"
              + (f" to {self.stamp(end)}" if end else "") + (f" at {args.speed:g}x" if args.speed > 0 else " as fast as possible"))
        while end is None or self.start + sim_t < end:
            t = self.start + sim_t
            if sim_t >= next_env:
                self.update_environment(t)
                next_env += ENV_PERIOD_S
            if sim_t >= next_summary:
                self.summary(t)
                next_summary += SUMMARY_PERIOD_S

            sim_t += step_s
            self.mesh.run_until(sim_t * 1000)

            if self.stream is not None:
                self.stream.poll()
                if sim_t >= next_flush:
                    self.stream.flush()
                    next_flush += args.batch_seconds

            if args.speed > 0:
                behind = real_start + sim_t / args.speed - time.monotonic()
                if behind > 0:
                    time.sleep(behind)

    def close(self):
        if self.stream is not None:
            self.stream.close()
        if self.log is not None:
            self.log.close()
        if self.truth is not None:
            self.truth_file.close()


def lon_lat(text):
    lon, lat = (float(v) for v in text.split(","))
    return lon, lat


def main():
    parser = argparse.ArgumentParser(description="Simulated Yggdrasil deployment that streams like the Jetson hub")
    parser.add_argument("nodes", help="JSON of node ids to [lon, lat] (dict, or list of {id, lon, lat})")
    parser.add_argument("--events", default=None, help="JSON list of {type: fire|drought|flood, start, end, polygon: [[lon, lat], ...]}")
    parser.add_argument("--ws", default=None, help="Websocket endpoint (e.g. ws://host:6767/hub) to stream batched binary readings to; CSV logging is used if omitted")
    parser.add_argument("--batch-seconds", type=float, default=jetson_hub.BATCH_PERIOD_S, help="Simulated seconds readings are held before being streamed together in one frame")
    parser.add_argument("--csv", default="log.csv", help="CSV file to append readings to when --ws is not given")
    parser.add_argument("--truth", default=None, help="Also write the true per-node environment and active events at every sample to this CSV")
    parser.add_argument("--start", default=None, help="Simulated start time (ISO 8601 or unix seconds), defaults to now")
    parser.add_argument("--end", default=None, help="Simulated end time, defaults to --hours, the end of the last event, or forever")
    parser.add_argument("--hours", type=float, default=None, help="Simulated duration in hours")
    parser.add_argument("--speed", type=float, default=1.0, help="Simulated seconds per real second (0 = as fast as possible)")
    parser.add_argument("--seed", type=int, default=1, help="Seed for weather, placement noise and the radio channel")
    parser.add_argument("--weather", choices=["auto", "synthetic"], default="auto", help="auto pulls Open-Meteo for Havenwoods and fills gaps with synthetic climatology")
    parser.add_argument("--address", type=int, default=100, help="Yggdrasil/LoRa address of the hub")
    parser.add_argument("--hub", type=lon_lat, default=None, help="Hub position as LON,LAT, defaults to the node centroid")
    parser.add_argument("--hub-gain-db", type=float, default=3.0, help="Extra link gain at the hub for its mast/antenna")
    parser.add_argument("--max-children", type=int, default=jetson_hub.MAX_CHILDREN, help="Maximum direct children of the hub (0 = unlimited)")
    parser.add_argument("--sf", type=int, default=7, help="LoRa spreading factor (7-12)")
    parser.add_argument("--bw", type=int, default=125000, choices=sorted(jetson_hub.BANDWIDTH_CODES), help="LoRa bandwidth in Hz")
    parser.add_argument("--cr", type=int, default=1, choices=[1, 2, 3, 4], help="LoRa coding rate (1 = 4/5)")
    parser.add_argument("--preamble", type=int, default=4, choices=[4, 5, 6, 7], help="LoRa programmed preamble")
    parser.add_argument("--power", type=int, default=15, choices=range(16), help="RF output power in dBm")
    parser.add_argument("--period-ms", type=int, default=60_000, help="Node radio period, as the stm32 period_ms option")
    parser.add_argument("--sample-ms", type=int, default=60_000, help="Node sample interval, as the stm32 sample_ms option")
    parser.add_argument("--radio-wake-ms", type=int, default=200, help="Node radio wake lead time, as the stm32 radio_wake_ms option")
    parser.add_argument("--beacon-periods", type=int, default=1, help="Periods between root beacons, as the stm32 beacon_periods option")
    parser.add_argument("--drift-ppm", type=float, default=15.0, help="Std dev of each node's clock error against the hub")
    parser.add_argument("--boot-spread", type=float, default=120.0, help="Nodes power on at random within this many seconds")
    parser.add_argument("--path-loss-exponent", type=float, default=3.3, help="Log-distance path loss exponent for ground level nodes under canopy")
    parser.add_argument("--shadowing-db", type=float, default=6.0, help="Std dev of fixed per-link shadowing")
    parser.add_argument("--fading-db", type=float, default=2.0, help="Std dev of per-frame fading")
    parser.add_argument("--no-collisions", action="store_true", help="Overlapping frames no longer corrupt each other, to separate the environment from MAC contention")
    parser.add_argument("--quiet", action="store_true", help="Only print joins, losses, destroyed nodes and periodic summaries")
    parser.add_argument("--verbose", action="store_true", help="Also print boots and queued series")
    args = parser.parse_args()

    args.start = time.time() if args.start is None else parse_time(args.start)
    nodes = load_nodes(args.nodes)
    if args.end is not None:
        args.end = parse_time(args.end)
    elif args.hours is not None:
        args.end = args.start + args.hours * 3600.0
    elif args.events is not None:
        span = Events.load(args.events, Projection(*HAVENWOODS.center)).span()
        args.end = None if span is None else max(span[1], args.start + 3600.0)
    if args.end is None and args.speed <= 0:
        parser.error("--speed 0 needs --end, --hours or events to know when to stop")

    print("Yggdrasil simulator!")
    sim = Simulation(args, nodes)
    try:
        sim.run()
    except KeyboardInterrupt:
        print("\nShutting down.")
    finally:
        sim.close()


if __name__ == "__main__":
    main()
