# sim

Simulated Havenwoods deployment for testing the digital shadow before the nodes go in the ground. Every node runs the stm32 runtime's loop (sampling, reading series, radio wake/sleep) on the real `yggdrasil` protocol, the hub runs on the same `libyggdrasil.so` the Jetson uses, and readings come out through the Jetson's CSV logger or websocket stream unchanged.

## Build

```sh
(cd ../yggdrasil && zig build clib -Doptimize=ReleaseSafe)
zig build --release
pip install -r requirements.txt
```

## Run

```sh
# stream to the relay in real time, like the Jetson would
python simulate.py examples/havenwoods_nodes.json --events examples/havenwoods_events.json --ws ws://localhost:6767/hub

# replay a past week as fast as possible into a CSV, with the ground truth alongside
python simulate.py examples/havenwoods_nodes.json --events examples/havenwoods_events.json \
    --start 2026-07-10T00:00:00-05:00 --hours 168 --speed 0 --csv week.csv --truth week_truth.csv --quiet
```

`--speed` is simulated seconds per real second (default 1, `0` runs flat out). Without `--end`/`--hours` the run stops after the last event has decayed, or runs forever when there are no events. Weather comes from Open-Meteo (ERA5 archive for the past, forecast for the last 92 days through 16 days ahead) for Havenwoods, with synthetic Milwaukee climatology filling anything it can't cover; `--weather synthetic` skips the network entirely.

`--truth` writes the true environment at every sample with the events acting on that node, for scoring what the shadow predicts against what actually happened.

## Inputs

Nodes, as a dict of id to `[lon, lat]` or a list of objects:

```json
[{"id": 1, "lon": -87.9800, "lat": 43.1220}, {"id": 2, "lon": -87.9750, "lat": 43.1260}]
```

The hub sits at the node centroid unless `--hub LON,LAT` is given.

Events:

```json
[
  {"type": "fire", "start": "2026-07-14T15:00:00-05:00", "end": "2026-07-14T17:30:00-05:00",
   "polygon": [[-87.9832, 43.1300], [-87.9790, 43.1305], [-87.9785, 43.1275], [-87.9830, 43.1270]]}
]
```

| Field | |
| --- | --- |
| `type` | `fire`, `drought` or `flood` (`flooding` works too) |
| `start`, `end` | ISO 8601 (local time if no offset) or unix seconds |
| `polygon` | `[lon, lat]` ring |
| `intensity` | scales the effect, default 1 |
| `ramp_minutes`, `decay_minutes`, `reach_m` | override how fast it builds, how long it lingers after `end`, and how far past the edge it's felt |

| Event | Effect |
| --- | --- |
| fire | up to +90 C at full strength, drier air, heat carried further downwind; nodes are lost once it passes 85 C (the BME688's limit) |
| drought | warmer (mostly in daylight), up to 45% less water vapour |
| flood | cooler, air pulled toward saturation, +6 dB loss on links through flooded nodes |

## Radio

Links use a log-distance path loss at 915 MHz (`--path-loss-exponent`, default 3.3 for ground level under canopy) with fixed per-link shadowing and per-frame fading. Frames take their real airtime and UART time, radios are half duplex and only hear while awake, and overlapping frames corrupt each other unless one is 6 dB stronger. `--no-collisions` turns that last part off to look at the environment without MAC contention.
