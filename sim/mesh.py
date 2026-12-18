import ctypes
import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "jetson"))
import yggdrasil

STATUS = ["booted", "joined", "lost_root", "queued", "send_failed", "measure_failed", "neighbor_lost"]
COUNTERS = ["sent", "delivered", "corrupted", "weak", "deaf"]

FREQ_HZ = 915e6
NOISE_FIGURE_DB = 6.0


class Config(ctypes.Structure):
    _fields_ = [
        ("spreading_factor", ctypes.c_uint8),
        ("coding_rate", ctypes.c_uint8),
        ("preamble", ctypes.c_uint8),
        ("tx_power_dbm", ctypes.c_int8),
        ("bandwidth_hz", ctypes.c_uint32),
        ("period_ms", ctypes.c_uint32),
        ("sample_ms", ctypes.c_uint32),
        ("radio_wake_ms", ctypes.c_uint32),
        ("beacon_periods", ctypes.c_uint8),
        ("noise_floor_dbm", ctypes.c_float),
        ("fading_db", ctypes.c_float),
        ("seed", ctypes.c_uint64),
        ("collisions", ctypes.c_bool),
    ]


_SAMPLE_CB = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_uint8, ctypes.c_uint64, ctypes.POINTER(ctypes.c_float))
_DELIVER_CB = ctypes.CFUNCTYPE(
    None,
    ctypes.c_uint8,
    ctypes.c_uint8,
    ctypes.c_uint8,
    ctypes.c_bool,
    ctypes.POINTER(ctypes.c_uint8),
    ctypes.c_size_t,
    ctypes.c_int16,
    ctypes.c_int16,
    ctypes.c_uint64,
)
_STATUS_CB = ctypes.CFUNCTYPE(None, ctypes.c_uint8, ctypes.c_uint8, ctypes.c_int32, ctypes.c_int32, ctypes.c_uint64)


def noise_floor_dbm(bandwidth_hz):
    return -174.0 + 10.0 * math.log10(bandwidth_hz) + NOISE_FIGURE_DB


def path_loss_db(distance_m, exponent):
    reference = 20.0 * math.log10(4.0 * math.pi * FREQ_HZ / 299_792_458.0)
    return reference + 10.0 * exponent * math.log10(max(distance_m, 1.0))


def _find_sim_library():
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.environ.get("YGGSIM_LIB"), os.path.join(here, "zig-out", "lib", "libyggsim.so")):
        if path and os.path.exists(path):
            return path
    raise OSError("libyggsim.so not found; build it with `zig build --release` in sim/ or set YGGSIM_LIB")


def _load():
    # libyggsim leaves the hub's ygg_* symbols undefined so the hub runs on the same library as the Jetson
    ctypes.CDLL(yggdrasil._find_library(), mode=ctypes.RTLD_GLOBAL)
    lib = ctypes.CDLL(_find_sim_library())
    lib.ysim_init.argtypes = [ctypes.POINTER(Config), _SAMPLE_CB, _DELIVER_CB, _STATUS_CB]
    lib.ysim_init.restype = ctypes.c_int
    lib.ysim_add_hub.argtypes = [ctypes.c_uint8, ctypes.c_uint64, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint16]
    lib.ysim_add_hub.restype = ctypes.c_int
    lib.ysim_add_node.argtypes = [ctypes.c_uint8, ctypes.c_uint64, ctypes.c_float]
    lib.ysim_add_node.restype = ctypes.c_int
    lib.ysim_set_loss.argtypes = [ctypes.c_size_t, ctypes.c_size_t, ctypes.c_float]
    lib.ysim_set_loss.restype = None
    lib.ysim_set_attenuation.argtypes = [ctypes.c_size_t, ctypes.c_float]
    lib.ysim_set_attenuation.restype = None
    lib.ysim_set_alive.argtypes = [ctypes.c_size_t, ctypes.c_bool]
    lib.ysim_set_alive.restype = None
    lib.ysim_run_until.argtypes = [ctypes.c_uint64]
    lib.ysim_run_until.restype = None
    lib.ysim_now.argtypes = []
    lib.ysim_now.restype = ctypes.c_uint64
    lib.ysim_counter.argtypes = [ctypes.c_uint8]
    lib.ysim_counter.restype = ctypes.c_uint64
    lib.ysim_node_info.argtypes = [ctypes.c_size_t, ctypes.POINTER(ctypes.c_int32 * 3)]
    lib.ysim_node_info.restype = ctypes.c_bool
    return lib


class Mesh(object):
    def __init__(self, config, on_sample, on_packet, on_status):
        self._lib = _load()
        self.on_sample = on_sample
        self.on_packet = on_packet
        self.on_status = on_status
        self._sample_cb = _SAMPLE_CB(self._c_sample)
        self._deliver_cb = _DELIVER_CB(self._c_deliver)
        self._status_cb = _STATUS_CB(self._c_status)
        self.config = config
        err = self._lib.ysim_init(ctypes.byref(config), self._sample_cb, self._deliver_cb, self._status_cb)
        if err != 0:
            raise ValueError(f"invalid simulator config ({err})")

    def _c_sample(self, addr, at_ms, out):
        try:
            values = self.on_sample(addr, at_ms)
        except Exception as e:
            print(f"sample callback error: {e}")
            return 1
        if values is None:
            return 1
        for i, value in enumerate(values):
            out[i] = value
        return 0

    def _c_deliver(self, origin, from_addr, dest, broadcast, ptr, length, rssi, snr, at_ms):
        try:
            self.on_packet(origin, from_addr, dest, broadcast, ctypes.string_at(ptr, length), rssi, snr, at_ms)
        except Exception as e:
            print(f"packet callback error: {e}")

    def _c_status(self, addr, event, a, b, at_ms):
        try:
            self.on_status(addr, STATUS[event], a, b, at_ms)
        except Exception as e:
            print(f"status callback error: {e}")

    def add_hub(self, address, at_ms, root_beacon_ms, max_children, root_seq):
        index = self._lib.ysim_add_hub(address, at_ms, root_beacon_ms, max_children, root_seq & 0xFFFF)
        if index < 0:
            raise ValueError(f"could not add hub {address}")
        return index

    def add_node(self, address, boot_ms, drift_ppm):
        index = self._lib.ysim_add_node(address, boot_ms, drift_ppm)
        if index < 0:
            raise ValueError(f"could not add node {address} (duplicate or out of range)")
        return index

    def set_loss(self, a, b, db):
        self._lib.ysim_set_loss(a, b, db)

    def set_attenuation(self, index, db):
        self._lib.ysim_set_attenuation(index, db)

    def set_alive(self, index, alive):
        self._lib.ysim_set_alive(index, alive)

    def run_until(self, ms):
        self._lib.ysim_run_until(int(ms))

    def now_ms(self):
        return self._lib.ysim_now()

    def counters(self):
        return {name: self._lib.ysim_counter(i) for i, name in enumerate(COUNTERS)}

    def node_info(self, index):
        out = (ctypes.c_int32 * 3)()
        if not self._lib.ysim_node_info(index, ctypes.byref(out)):
            return None
        via, hops, neighbors = out
        return (None if via < 0 else via), (None if hops < 0 else hops), neighbors
