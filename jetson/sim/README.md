# Simulated hub

`jetson/sim_hub.py` replays a JSON scenario of timestamped mesh messages so you can
build and test the topology GUI without a Jetson, radio, or mesh.

The simulator is not a mock of the hub's output. It subclasses `jetson_hub.Hub` and
encodes every message as the same `OP_READING_SERIES` packet the node firmware sends
(a Python copy of `ReadingSeries.write` in `yggdrasil/src/app_packet.zig`). It then
hands each packet to the real `Hub.on_packet`. Parsing, record building, CSV rows,
batching, and the binary websocket frames all come from the code that runs on the
Jetson. Only the radio and the link layer (`libyggdrasil.so`) are simulated, so you do
not need Zig or a built library.

## Running

```sh
pip install websocket-client websockets

# relay the GUI / ROSIE connects to (ws://localhost:6767/rosie)
python debug_server.py

# simulated hub: 30x speed, flush a frame every 2 real seconds
python sim_hub.py sim/example_topology.json --ws ws://localhost:6767/hub --speed 30 --batch-seconds 2
```

Switching to the real network means changing only the hub command. The relay and
the GUI stay as they are:

```sh
python jetson_hub.py --ws ws://<relay-host>:6767/hub
```

| Flag | Meaning |
| --- | --- |
| `--ws`, `--batch-seconds`, `--csv`, `--address` | Same as `jetson_hub.py`. Without `--ws`, readings go to CSV. |
| `--speed N` | Play N scenario seconds per real second. Record timestamps follow scenario time. `--batch-seconds` stays in real seconds. |
| `--loop` | Repeat the scenario until Ctrl-C. Timestamps keep increasing across repeats. |
| `--seed N` | Make the generated sensor values repeatable. |
| `--trace` | Print each simulated packet. |

## What the GUI receives

Each record carries the fields the real hub sends:

- `node`: the node that took the reading (the packet origin).
- `via`: the hub's direct neighbor that delivered the packet (the last hop).
- `rssi` / `snr`: signal on the `via` → hub link for that packet.
- `readings.link_parent` / `readings.link_rssi`: the origin's own parent and the
  RSSI on that first hop. They arrive as floats (e.g. `100.0`) because stream extras
  are encoded as f32, the same as on the real hub.

So each record gives two edges: `node → link_parent` (with `link_rssi`) and
`via → hub` (with `rssi`).

## Scenario format

```json
{
  "start": "2026-12-09T08:00:00",
  "nodes": { "4": {"t": 57.0, "h": 71.0} },
  "events": [
    {"at": 0,   "type": "hello", "from": 1, "rssi": -48},
    {"at": 5,   "origin": 1, "parent": 100, "link_rssi": -48},
    {"at": 60,  "origin": 3, "parent": 1, "link_rssi": -77},
    {"at": 400, "type": "lost", "neighbor": 1}
  ]
}
```

- `start` (optional): the scenario's start as wall-clock time. If omitted, the
  scenario starts now.
- `nodes` (optional): starting sensor values per node, as `t` (°F), `p` (hPa),
  `h` (%), and `g` (Ω). Values you leave out get defaults, and each new sample
  drifts randomly from the previous one.
- `events`: the scenario's messages. `at` is seconds after start. Events play in `at`
  order.

### `readings` (the default `type`): one series packet arriving at the hub

| Key | Default | Meaning |
| --- | --- | --- |
| `origin` | required | Node that took the readings. |
| `parent`, `link_rssi` | the node's last values | The origin's parent and the RSSI on that link. Give both or neither. After you set them once, later events reuse them, as the firmware does. |
| `link` | `true` | `false` sends the packet without the parent-link fields. |
| `from` | follows the parents | The hub neighbor that delivers the packet. If omitted, it is found by following `parent`s from the origin up to the hub. |
| `rssi`, `snr` | `from`'s link RSSI to the hub, `9` | Signal of the frame as received at the hub. |
| `samples`, `interval_s`, `age_s` | `1`, `60`, `0` | Number of samples, spacing between them, and age of the newest sample. `interval_s` must be a multiple of 10 and at most 2550. |
| `readings` | random drift | Exact `t`/`p`/`h`/`g` values to use for the newest sample. |

### `hello`

`{"type": "hello", "from": N}`: a broadcast HELLO from N. The hub prints it, and N is
added to the neighbor list.

### `lost`

`{"type": "lost", "neighbor": N}`: the hub's link layer drops N. This only changes
the hub's console output and the simulator's routing state: the real hub sends
nothing upstream when a neighbor is lost. The simulator forgets the parent links of
N and of N's children, so their next events must give `parent` again.

`example_topology.json` covers nodes joining, a node three hops out (4 → 3 → 1 →
hub), batched series, losing a neighbor, a node switching to a new parent, and a node
rejoining.

## What is not simulated

The link layer (beacons, acks, retries, neighbor timeouts, max-children refusals),
packet loss, and radio drift checks. The scenario decides what reaches the hub. The
simulator does not decide that.
