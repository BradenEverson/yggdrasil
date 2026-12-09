import argparse
import json
import math
import os
import random
import struct
import time
from datetime import datetime

import jetson_hub
import yggdrasil

DEFAULT_RSSI = -70
DEFAULT_SNR = 9
DEFAULT_INTERVAL_S = 60
DEFAULT_READINGS = {"t": 62.0, "p": 1013.0, "h": 55.0, "g": 80_000.0}
WALK_STEP = {"t": 0.4, "p": 0.3, "h": 0.8, "g": 1500.0}

SERIES_FIELDS = ["t", "p", "h", "g"]
SERIES_INTERVAL_UNIT_S = 10
SERIES_MAX_INTERVAL_S = 255 * SERIES_INTERVAL_UNIT_S
SERIES_ESCAPE = 0x80
SERIES_LINK_BIT = 0x80


def _raw_reading(field, value):
    if value is None:
        return None
    if field == "t":
        return int(round((value - 32.0) * 5.0 / 9.0 * 100.0)) & 0xFFFF
    if field == "p":
        return int(round(value * 10.0)) & 0xFFFF
    if field == "h":
        return int(round(value * 100.0)) & 0xFFFF
    return int(round(math.log2(max(value, 1.0)) * 2048.0)) & 0xFFFF


def encode_reading_series(origin, interval_s, age_s, link, samples):
    mask = 0
    for f, raw in enumerate(raws[0]):
        if raw is not None:
            mask |= 1 << f
    if mask == 0:
        raise ValueError("first sample has no t/p/h/g readings")

    out = bytearray([origin, mask | SERIES_LINK_BIT if link else mask, len(samples), interval_s // SERIES_INTERVAL_UNIT_S])
    out += struct.pack(">H", age_s)
    if link:
        out += struct.pack(">Bb", link[0], link[1])

    prev = [0] * len(SERIES_FIELDS)
    for i, sample in enumerate(raws):
        for f, raw in enumerate(sample):
            if not mask & (1 << f):
                continue
            v = prev[f] if raw is None else raw
            delta = ((v - prev[f]) & 0xFFFF) - (0x10000 if (v - prev[f]) & 0x8000 else 0)
            if i != 0 and -127 <= delta <= 127:
                out += struct.pack(">b", delta)
            else:
                if i != 0:
                    out.append(SERIES_ESCAPE)
                out += struct.pack(">H", v)
            prev[f] = v
    return bytes([yggdrasil.OP_READING_SERIES]) + bytes(out)


class ScenarioError(ValueError):
    pass


def _int(event, key, lo, hi):
    value = event.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise ScenarioError(f"event at {event.get('at')}s: '{key}' must be an integer {lo}..{hi}, got {value!r}")
    return value


def load_scenario(path):
    with open(path) as f:
        scenario = json.load(f)

    nodes = {}
    for addr, readings in scenario.get("nodes", {}).items():
        unknown = set(readings) - set(SERIES_FIELDS)
        if unknown:
            raise ScenarioError(f"node {addr}: unknown readings {sorted(unknown)} (use t, p, h, g)")
        nodes[int(addr)] = dict(DEFAULT_READINGS, **readings)

    events = []
    for event in scenario.get("events", []):
        kind = event.get("type", "readings")
        at = event.get("at")
        if not isinstance(at, (int, float)) or at < 0:
            raise ScenarioError(f"event {event!r}: 'at' must be seconds >= 0 from scenario start")
        if kind == "readings":
            _int(event, "origin", 0, yggdrasil.MAX_ADDRESS)
            if "origin" not in event:
                raise ScenarioError(f"event at {at}s: readings need an 'origin'")
            _int(event, "from", 0, yggdrasil.MAX_ADDRESS)
            _int(event, "parent", 0, yggdrasil.MAX_ADDRESS)
            _int(event, "link_rssi", -128, 127)
            _int(event, "rssi", -128, 127)
            _int(event, "snr", -128, 127)
            _int(event, "samples", 1, 255)
            _int(event, "age_s", 0, 0xFFFF)
            interval = _int(event, "interval_s", SERIES_INTERVAL_UNIT_S, SERIES_MAX_INTERVAL_S)
            if interval is not None and interval % SERIES_INTERVAL_UNIT_S:
                raise ScenarioError(f"event at {at}s: 'interval_s' must be a multiple of {SERIES_INTERVAL_UNIT_S}")
            if not isinstance(event.get("link", True), bool):
                raise ScenarioError(f"event at {at}s: 'link' must be true or false")
            if ("parent" in event) != ("link_rssi" in event):
                raise ScenarioError(f"event at {at}s: give 'parent' and 'link_rssi' together (the firmware sends both or neither)")
            unknown = set(event.get("readings", {})) - set(SERIES_FIELDS)
            if unknown:
                raise ScenarioError(f"event at {at}s: unknown readings {sorted(unknown)} (use t, p, h, g)")
        elif kind == "hello":
            _int(event, "from", 0, yggdrasil.MAX_ADDRESS)
            if "from" not in event:
                raise ScenarioError(f"event at {at}s: hello needs 'from'")
        elif kind == "lost":
            _int(event, "neighbor", 0, yggdrasil.MAX_ADDRESS)
            if "neighbor" not in event:
                raise ScenarioError(f"event at {at}s: lost needs 'neighbor'")
        else:
            raise ScenarioError(f"event at {at}s: unknown type {kind!r} (readings, hello, lost)")
        events.append(dict(event, type=kind))

    events.sort(key=lambda e: e["at"])
    start = scenario.get("start")
    start_epoch = datetime.fromisoformat(start).timestamp() if start else None
    return nodes, events, start_epoch


class SimHub(jetson_hub.Hub):
    def __init__(self, log, stream, address, nodes, clock, rng, trace=False):
        self.trace = trace
        self.stream = stream
        self.log = log
        self.address = address
        self.last_rssi = None
        self.last_snr = None
        self.clock = clock
        self.rng = rng
        self.state = {addr: dict(r) for addr, r in nodes.items()}
        self.links = {}
        self.hub_link_rssi = {}
        self.known_neighbors = []

    def make_record(self, origin, from_addr, readings, age_s):
        return jetson_hub.make_record(origin, from_addr, readings, age_s, self.last_rssi, self.last_snr, self.clock())

    def resolve_from(self, origin):
        node, seen = origin, set()
        while node not in seen:
            seen.add(node)
            parent = self.links.get(node, (None,))[0]
            if parent is None:
                break
            if parent == self.address:
                return node
            node = parent
        raise ScenarioError(f"no route from node {origin} to hub {self.address}: give 'from' or the parents along the path")

    def sample(self, origin, explicit):
        current = self.state.setdefault(origin, dict(DEFAULT_READINGS))
        if explicit:
            current.update(explicit)
            return dict(current)
        for field, step in WALK_STEP.items():
            current[field] += self.rng.uniform(-step, step)
        return dict(current)

    def deliver(self, from_addr, rssi, snr, origin, broadcast, body):
        self.last_rssi = rssi
        self.last_snr = snr
        if self.trace:
            print(f"{time.monotonic():.3f} rx app {origin}=>{self.address} via {from_addr} op={body[0]} len={len(body) - 1} rssi={rssi} snr={snr}")
        if from_addr not in self.known_neighbors:
            self.set_neighbors(self.known_neighbors + [from_addr])
        self.on_packet(origin, from_addr, self.address, broadcast, body)

    def set_neighbors(self, neighbors):
        self.known_neighbors = neighbors
        print(f"Neighbors: {neighbors}")

    def play(self, event):
        kind = event["type"]
        if kind == "hello":
            self.deliver(event["from"], event.get("rssi", DEFAULT_RSSI), event.get("snr", DEFAULT_SNR),
                         event["from"], True, bytes([yggdrasil.OP_HELLO]))
        elif kind == "lost":
            neighbor = event["neighbor"]
            print(f"Lost neighbor {neighbor}")
            if neighbor in self.known_neighbors:
                self.set_neighbors([n for n in self.known_neighbors if n != neighbor])
            for node, (parent, _) in list(self.links.items()):
                if node == neighbor or parent == neighbor:
                    self.links.pop(node)
        else:
            self.play_readings(event)

    def play_readings(self, event):
        origin = event["origin"]
        if "parent" in event:
            self.links[origin] = (event["parent"], event["link_rssi"])
            if event["parent"] == self.address:
                self.hub_link_rssi[origin] = event["link_rssi"]
        link = self.links.get(origin) if event.get("link", True) else None
        from_addr = event.get("from")
        if from_addr is None:
            from_addr = self.resolve_from(origin)
        rssi = event.get("rssi", self.hub_link_rssi.get(from_addr, DEFAULT_RSSI))
        snr = event.get("snr", DEFAULT_SNR)

        count = event.get("samples", 1)
        samples = [self.sample(origin, event.get("readings") if i == count - 1 else None) for i in range(count)]
        body = encode_reading_series(origin, event.get("interval_s", DEFAULT_INTERVAL_S), event.get("age_s", 0), link, samples)
        self.deliver(from_addr, rssi, snr, origin, False, body)


def run(hub, events, speed, loop, scenario_start, set_epoch):
    print("Hub running...")
    duration = events[-1]["at"] if events else 0.0
    t0 = time.monotonic()
    i = 0
    while True:
        elapsed = (time.monotonic() - t0) * speed
        while i < len(events) and events[i]["at"] <= elapsed:
            hub.play(events[i])
            i += 1
        if hub.stream is not None:
            hub.stream.poll()

        if i == len(events):
            if not loop:
                print("Scenario finished")
                return
            set_epoch(scenario_start() + duration + 1)
            t0 = time.monotonic()
            i = 0
            print("Scenario restarting")
        time.sleep(jetson_hub.LOOP_SLEEP_S)


def main():
    parser = argparse.ArgumentParser(description="Simulated Yggdrasil hub: replays a JSON scenario through jetson_hub's packet handling and output")
    parser.add_argument("scenario", help="Scenario JSON file (see sim/README.md)")
    parser.add_argument("--address", type=int, default=100, help="Yggdrasil address of the hub (same as jetson_hub.py)")
    parser.add_argument("--ws", default=None, help="Websocket endpoint to stream to, as in jetson_hub.py; CSV logging is used if omitted")
    parser.add_argument("--batch-seconds", type=float, default=jetson_hub.BATCH_PERIOD_S, help="How long readings are held before being streamed together in one frame (real seconds)")
    parser.add_argument("--csv", default="log.csv", help="CSV file to append readings to when --ws is not given")
    parser.add_argument("--trace", action="store_true", help="Print every simulated packet received")
    parser.add_argument("--speed", type=float, default=1.0, help="Scenario seconds per real second (record timestamps follow scenario time)")
    parser.add_argument("--loop", action="store_true", help="Repeat the scenario until interrupted")
    parser.add_argument("--seed", type=int, default=None, help="Random seed for generated sensor readings")
    args = parser.parse_args()
    if args.speed <= 0:
        parser.error("--speed must be > 0")

    try:
        nodes, events, start_epoch = load_scenario(args.scenario)
    except (OSError, ValueError) as e:
        parser.error(f"bad scenario {args.scenario}: {e}")

    print(f"Simulated Jetson Nano Hub! ({len(events)} events from {args.scenario}, {args.speed:g}x)")

    stream = None
    log = None
    if args.ws is not None:
        stream = jetson_hub.WebSocketStream(args.ws, args.batch_seconds)
        print(f"Streaming readings to {args.ws} every {args.batch_seconds:g} s")
    else:
        log = jetson_hub.CsvLog(args.csv)
        print(f"Logging to {os.path.abspath(args.csv)}")

    epoch = [time.time() if start_epoch is None else start_epoch]
    real_t0 = [time.monotonic()]

    def set_epoch(value):
        epoch[0] = value
        real_t0[0] = time.monotonic()

    def clock():
        return epoch[0] + (time.monotonic() - real_t0[0]) * args.speed

    hub = SimHub(log, stream, args.address, nodes, clock, random.Random(args.seed), trace=args.trace)
    try:
        run(hub, events, args.speed, args.loop, lambda: epoch[0], set_epoch)
    except ScenarioError as e:
        print(f"Scenario error: {e}")
    except KeyboardInterrupt:
        print("\nShutting down.")
    finally:
        if log is not None:
            log.close()
        if stream is not None:
            stream.close()


if __name__ == "__main__":
    main()
