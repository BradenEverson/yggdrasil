import json
import math
from datetime import datetime

KM_PER_DEG_LAT = 111.32
MIN_STRENGTH = 0.005

# ramp/decay in minutes, reach in meters (how far past the polygon edge the event is still felt)
EVENT_TYPES = {
    "fire": {"ramp": 15.0, "decay": 45.0, "reach": 40.0},
    "drought": {"ramp": None, "decay": 36 * 60.0, "reach": 250.0},
    "flood": {"ramp": 120.0, "decay": 8 * 60.0, "reach": 30.0},
}
ALIASES = {"flooding": "flood", "wildfire": "fire"}
DROUGHT_MAX_RAMP_MIN = 3 * 24 * 60.0


class Projection(object):
    def __init__(self, lat, lon):
        self.lat = lat
        self.lon = lon
        self.m_per_deg_lat = KM_PER_DEG_LAT * 1000.0
        self.m_per_deg_lon = self.m_per_deg_lat * math.cos(math.radians(lat))

    def xy(self, lon, lat):
        return (lon - self.lon) * self.m_per_deg_lon, (lat - self.lat) * self.m_per_deg_lat


def parse_time(value):
    if isinstance(value, (int, float)):
        return float(value)
    when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if when.tzinfo is None:
        when = when.astimezone()
    return when.timestamp()


def _inside(x, y, polygon):
    inside = False
    j = len(polygon) - 1
    for i in range(len(polygon)):
        xi, yi = polygon[i]
        xj, yj = polygon[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def _nearest(x, y, polygon):
    best = (math.inf, x, y)
    for i in range(len(polygon)):
        ax, ay = polygon[i]
        bx, by = polygon[(i + 1) % len(polygon)]
        dx, dy = bx - ax, by - ay
        length = dx * dx + dy * dy
        u = 0.0 if length == 0 else min(max(((x - ax) * dx + (y - ay) * dy) / length, 0.0), 1.0)
        px, py = ax + u * dx, ay + u * dy
        d = math.hypot(x - px, y - py)
        if d < best[0]:
            best = (d, px, py)
    return best


class Event(object):
    def __init__(self, raw, projection, index):
        kind = str(raw["type"]).lower()
        kind = ALIASES.get(kind, kind)
        if kind not in EVENT_TYPES:
            raise ValueError(f"event {index}: unknown type {raw['type']!r} (expected fire, drought or flood)")
        defaults = EVENT_TYPES[kind]
        self.kind = kind
        self.name = raw.get("name", f"{kind}-{index}")
        self.start = parse_time(raw["start"])
        self.end = parse_time(raw["end"])
        if self.end <= self.start:
            raise ValueError(f"event {self.name}: end must be after start")
        points = raw["polygon"]
        if isinstance(points, dict):
            points = points["coordinates"][0]
        if len(points) < 3:
            raise ValueError(f"event {self.name}: polygon needs at least 3 [lon, lat] points")
        self.polygon = [projection.xy(float(lon), float(lat)) for lon, lat in points]
        self.intensity = float(raw.get("intensity", 1.0))
        ramp = raw.get("ramp_minutes", defaults["ramp"])
        if ramp is None:
            ramp = min(0.25 * (self.end - self.start) / 60.0, DROUGHT_MAX_RAMP_MIN)
        self.ramp_s = max(float(ramp) * 60.0, 1.0)
        self.decay_s = max(float(raw.get("decay_minutes", defaults["decay"])) * 60.0, 1.0)
        self.reach_m = float(raw.get("reach_m", defaults["reach"]))

    def envelope(self, t):
        if t < self.start:
            return 0.0
        rise = lambda at: min((at - self.start) / self.ramp_s, 1.0)
        if t <= self.end:
            return rise(t)
        return rise(self.end) * math.exp(-(t - self.end) / self.decay_s)

    def weight(self, x, y, wind_u, wind_v):
        if _inside(x, y, self.polygon):
            return 1.0
        d, px, py = _nearest(x, y, self.polygon)
        reach = self.reach_m
        speed = math.hypot(wind_u, wind_v)
        if self.kind == "fire" and d > 0 and speed > 0:
            # heat and smoke carry downwind of the burn
            along = ((x - px) * wind_u + (y - py) * wind_v) / (d * speed)
            reach *= 1.0 + 2.0 * max(along, 0.0) * min(speed / 5.0, 1.0)
        return math.exp(-d / reach)

    def strength(self, x, y, t, wind_u, wind_v):
        envelope = self.envelope(t)
        if envelope < MIN_STRENGTH:
            return 0.0
        s = self.intensity * envelope * self.weight(x, y, wind_u, wind_v)
        return s if s >= MIN_STRENGTH else 0.0


class Effects(object):
    def __init__(self):
        self.fire = 0.0
        self.drought = 0.0
        self.flood = 0.0
        self.active = []

    def add(self, event, s):
        setattr(self, event.kind, max(getattr(self, event.kind), s))
        self.active.append(f"{event.name}:{s:.3f}")

    def delta_c(self, sun):
        return 90.0 * self.fire + (1.0 + 3.0 * sun) * self.drought - (0.8 + 1.0 * sun) * self.flood

    @property
    def vapour_scale(self):
        return (1.0 + 0.3 * self.fire) * (1.0 - 0.45 * min(self.drought, 1.0))

    @property
    def saturate(self):
        return 0.85 * min(self.flood, 1.0)

    @property
    def attenuation_db(self):
        return 6.0 * min(self.flood, 1.0)

    def label(self):
        return ";".join(self.active)


class Events(object):
    def __init__(self, events):
        self.events = events

    @classmethod
    def load(cls, path, projection):
        if path is None:
            return cls([])
        with open(path) as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            raw = raw.get("events", [])
        return cls([Event(e, projection, i) for i, e in enumerate(raw)])

    def effects(self, x, y, t, wind_u, wind_v):
        effects = Effects()
        for event in self.events:
            s = event.strength(x, y, t, wind_u, wind_v)
            if s > 0.0:
                effects.add(event, s)
        return effects

    def span(self):
        if not self.events:
            return None
        return min(e.start for e in self.events), max(e.end + e.decay_s for e in self.events)
