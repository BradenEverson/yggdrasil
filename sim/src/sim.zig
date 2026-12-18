//! Simulated LoRa medium that runs the stm32 node runtime and the Jetson hub
//! loop against the real protocol, driven from simulate.py over a C ABI

const std = @import("std");
const ygg = @import("yggdrasil");

const Address = ygg.Address;
const NetworkPacket = ygg.NetworkPacket;
const Compact = ygg.AppPacket.CompactReadings;
const Series = ygg.AppPacket.ReadingSeries;

const MAX_RADIOS: usize = 255;
const MAX_RECEPTIONS: usize = 8192;
const FRAME_LEN = NetworkPacket.MAX_FRAME_LEN;

const HUB_LOOP_MS: u64 = 5;
const NODE_LOOP_MS: u64 = 1;
const MAX_RUNS_PER_MS: usize = 4;
const RADIO_WAKE_TOOK_MS: u64 = 180;
const RADIO_RESET_MS: u64 = 1_050;
const MAX_WRITES_PER_PASS = 4;
const MAX_HUB_WRITES = 64;
const MIN_STOP_MS: u32 = 3;
const MAX_SERIES_CAP: usize = 32;
const ROOT_ANNOUNCE_PERIOD_MS: u64 = 15 * 60_000;
const ROOT_ANNOUNCE_JITTER_MS: u64 = 30_000;
const CAPTURE_DB: f32 = 6.0;
const SNR_JITTER_DB: f32 = 0.5;
const MAX_REPORTED_SNR: f32 = 12.0;
const UNHEARD_DB: f32 = 1.0e9;

pub const Config = extern struct {
    spreading_factor: u8,
    coding_rate: u8,
    preamble: u8,
    tx_power_dbm: i8,
    bandwidth_hz: u32,
    period_ms: u32,
    sample_ms: u32,
    radio_wake_ms: u32,
    beacon_periods: u8,
    noise_floor_dbm: f32,
    fading_db: f32,
    seed: u64,
    collisions: bool,
};

pub const SampleFn = *const fn (addr: Address, at_ms: u64, out: *[3]f32) callconv(.c) c_int;
pub const DeliverFn = *const fn (origin: Address, from: Address, dest: Address, broadcast: bool, ptr: [*]const u8, len: usize, rssi: i16, snr: i16, at_ms: u64) callconv(.c) void;
pub const StatusFn = *const fn (addr: Address, event: u8, a: i32, b: i32, at_ms: u64) callconv(.c) void;

const Status = enum(u8) { booted, joined, lost_root, queued, send_failed, measure_failed, neighbor_lost };

const Counter = enum(u8) { sent, delivered, corrupted, weak, deaf };

const Radio = struct {
    addr: Address = 0,
    alive: bool = false,
    listening: bool = false,
    tx_until: u64 = 0,
    attenuation_db: f32 = 0,
};

const Reception = struct {
    rx: usize,
    rssi: f32,
    snr: f32,
    start: u64,
    end: u64,
    deliver_at: u64,
    corrupted: bool,
    weak: bool,
    len: usize,
    bytes: [FRAME_LEN]u8,
};

const Node = struct {
    radio: usize,
    ygg: ygg.Yggdrasil,
    rx_buf: [FRAME_LEN]u8,
    boot_at: u64,
    drift_ppm: f32,
    booting: bool,
    next_at: u64,
    ready_at: u64,
    waking: bool,
    wake_sampling: bool,
    wake_start: u32,
    wake_start_at: u64,
    radio_awake: bool,
    next_sample: u32,
    series: [MAX_SERIES_CAP]Compact,
    series_at: [MAX_SERIES_CAP]u32,
    series_len: usize,
    parent_rssi: ?i8,
    parent_rssi_from: Address,
    known_root: ?Address,
    rng_state: u32,
};

var cfg: Config = undefined;
var radio_params: ygg.lora.Radio = .{};
var samples_per_send: usize = 1;
var max_series: usize = 4;

var sample_cb: ?SampleFn = null;
var deliver_cb: ?DeliverFn = null;
var status_cb: ?StatusFn = null;

var radios: [MAX_RADIOS]Radio = @splat(.{});
var loss_db: [MAX_RADIOS][MAX_RADIOS]f32 = undefined;
var num_radios: usize = 0;
var nodes: [MAX_RADIOS]Node = undefined;
var is_node: [MAX_RADIOS]bool = @splat(false);

var receptions: [MAX_RECEPTIONS]Reception = undefined;
var num_receptions: usize = 0;

const HubWriteFn = *const fn (ptr: [*]const u8, len: usize) callconv(.c) c_int;
const HubPacketFn = *const fn (origin: Address, from: Address, dest: Address, broadcast: bool, ptr: [*]const u8, len: usize) callconv(.c) void;
const HubLostFn = *const fn (addr: Address) callconv(.c) void;

extern fn ygg_init(address: Address, is_root: bool, write: ?HubWriteFn, packet: ?HubPacketFn, lost: ?HubLostFn) void;
extern fn ygg_configure_power(period_ms: u32, spreading_factor: u8, bandwidth_hz: u32, coding_rate: u8, preamble: u8) void;
extern fn ygg_set_root_beacon(period_ms: u32) void;
extern fn ygg_set_max_children(max_children: u32) void;
extern fn ygg_set_root_seq(seq: u16) void;
extern fn ygg_set_time(ms: u32) void;
extern fn ygg_feed(ptr: [*]const u8, len: usize) c_int;
extern fn ygg_request_write() c_int;
extern fn ygg_announce_root() void;

var hub_radio: ?usize = null;
var hub_boot: u64 = 0;
var hub_next: u64 = 0;
var hub_ready: u64 = 0;
var hub_announce_at: u64 = 0;

var sim_now: u64 = 0;
var rng: u64 = 0;
var counters: [@intFromEnum(Counter.deaf) + 1]u64 = @splat(0);

var ctx_radio: usize = 0;
var ctx_clock: u32 = 0;
var ctx_cursor: u64 = 0;
var ctx_rssi: i16 = 0;
var ctx_snr: i16 = 0;

fn count(c: Counter) void {
    counters[@intFromEnum(c)] += 1;
}

fn status(addr: Address, event: Status, a: i32, b: i32) void {
    if (status_cb) |cb| cb(addr, @intFromEnum(event), a, b, sim_now);
}

fn nextRandom() u64 {
    rng +%= 0x9E3779B97F4A7C15;
    var z = rng;
    z = (z ^ (z >> 30)) *% 0xBF58476D1CE4E5B9;
    z = (z ^ (z >> 27)) *% 0x94D049BB133111EB;
    return z ^ (z >> 31);
}

fn uniform() f32 {
    return (@as(f32, @floatFromInt(nextRandom() >> 40)) + 0.5) / 16777216.0;
}

fn gauss() f32 {
    return @sqrt(-2.0 * @log(uniform())) * @cos(2.0 * std.math.pi * uniform());
}

fn snrThreshold() f32 {
    return -7.5 - 2.5 * @as(f32, @floatFromInt(@as(i32, cfg.spreading_factor) - 7));
}

fn reached(now: u32, deadline: u32) bool {
    return @as(i32, @bitCast(now -% deadline)) >= 0;
}

fn ceilMs(us: u64) u64 {
    return (us + 999) / 1000;
}

fn corruptFrom(r: usize, t: u64) void {
    for (receptions[0..num_receptions]) |*rec| {
        if (rec.rx == r and rec.end > t) rec.corrupted = true;
    }
}

fn transmit(from: usize, buf: []const u8, at: u64) u64 {
    const done = at + radio_params.frameMs(buf.len);
    const start = at + ceilMs(radio_params.uartUs(buf.len));
    const end = @min(start + ceilMs(radio_params.airtimeUs(buf.len)), done);
    radios[from].tx_until = done;
    corruptFrom(from, start);
    count(.sent);

    const floor = snrThreshold() - 10.0;
    for (0..num_radios) |r| {
        if (r == from) continue;
        const rr = &radios[r];
        if (!rr.alive) continue;
        const rssi = @as(f32, @floatFromInt(cfg.tx_power_dbm)) - loss_db[from][r] -
            radios[from].attenuation_db - rr.attenuation_db + gauss() * cfg.fading_db;
        const snr = rssi - cfg.noise_floor_dbm + gauss() * SNR_JITTER_DB;
        if (snr < floor) continue;
        if (!rr.listening or rr.tx_until > start) {
            count(.deaf);
            continue;
        }
        if (num_receptions == MAX_RECEPTIONS) break;

        var corrupted = false;
        for (receptions[0..num_receptions]) |*other| {
            if (!cfg.collisions) break;
            if (other.rx != r or other.end <= start or other.start >= end) continue;
            if (rssi < other.rssi + CAPTURE_DB) corrupted = true;
            if (other.rssi < rssi + CAPTURE_DB) other.corrupted = true;
        }

        const rec = &receptions[num_receptions];
        num_receptions += 1;
        rec.* = .{
            .rx = r,
            .rssi = rssi,
            .snr = snr,
            .start = start,
            .end = end,
            .deliver_at = done,
            .corrupted = corrupted,
            .weak = snr < snrThreshold(),
            .len = buf.len,
            .bytes = undefined,
        };
        @memcpy(rec.bytes[0..buf.len], buf);
    }
    return done;
}

fn nextDelivery() ?usize {
    var best: ?usize = null;
    for (receptions[0..num_receptions], 0..) |rec, i| {
        if (rec.deliver_at > sim_now) continue;
        if (best == null or rec.deliver_at < receptions[best.?].deliver_at) best = i;
    }
    return best;
}

fn deliverDue() void {
    while (nextDelivery()) |i| {
        const rec = receptions[i];
        num_receptions -= 1;
        receptions[i] = receptions[num_receptions];

        if (rec.weak) {
            count(.weak);
            continue;
        }
        if (rec.corrupted) {
            count(.corrupted);
            continue;
        }
        if (!radios[rec.rx].alive) continue;
        count(.delivered);
        const frame = rec.bytes[0..rec.len];
        if (hub_radio == rec.rx) hubReceive(&rec, frame) else if (is_node[rec.rx]) nodeReceive(&nodes[rec.rx], &rec, frame);
    }
}

fn signal(rec: *const Reception) [2]i16 {
    const rssi: i16 = @intFromFloat(@round(std.math.clamp(rec.rssi, -160.0, 0.0)));
    const snr: i16 = @intFromFloat(@round(std.math.clamp(rec.snr, -30.0, MAX_REPORTED_SNR)));
    return .{ rssi, snr };
}

fn localTime(n: *const Node, t: u64) u32 {
    const elapsed: f64 = @floatFromInt(t - n.boot_at);
    const scaled: u64 = @intFromFloat(elapsed * (1.0 + @as(f64, n.drift_ppm) * 1e-6));
    return @truncate(scaled);
}

fn simAfter(n: *const Node, t: u64, local_ms: u32) u64 {
    const real: f64 = @as(f64, @floatFromInt(local_ms)) / (1.0 + @as(f64, n.drift_ppm) * 1e-6);
    return t + @as(u64, @intFromFloat(@ceil(real)));
}

fn clock() u32 {
    return ctx_clock;
}

fn nodeRead(buf: []u8) ygg.YggdrasilError![]u8 {
    return buf[0..0];
}

fn nodeWrite(buf: []u8) ygg.YggdrasilError!void {
    ctx_cursor = transmit(ctx_radio, buf, ctx_cursor);
}

fn onNodePacket(packet: NetworkPacket) void {
    _ = packet;
}

fn onNodeLost(addr: Address) void {
    status(radios[ctx_radio].addr, .neighbor_lost, addr, 0);
}

fn hubWrite(ptr: [*]const u8, len: usize) callconv(.c) c_int {
    ctx_cursor = transmit(ctx_radio, ptr[0..len], ctx_cursor);
    return 0;
}

fn onHubPacket(origin: Address, from: Address, dest: Address, broadcast: bool, ptr: [*]const u8, len: usize) callconv(.c) void {
    const cb = deliver_cb orelse return;
    cb(origin, from, dest, broadcast, ptr, len, ctx_rssi, ctx_snr, sim_now);
}

fn onHubLost(addr: Address) callconv(.c) void {
    status(radios[ctx_radio].addr, .neighbor_lost, addr, 0);
}

fn setNodeCtx(n: *Node, t: u64) void {
    ctx_radio = n.radio;
    ctx_clock = localTime(n, t);
    ctx_cursor = t;
}

fn power() ygg.Power {
    return .{
        .period_ms = cfg.period_ms,
        .radio = radio_params,
        .radio_wake_ms = cfg.radio_wake_ms,
        .beacon_periods = cfg.beacon_periods,
        .neighbor_timeout_ms = 30 * cfg.period_ms,
    };
}

fn bootNode(n: *Node, t: u64) void {
    const r = n.radio;
    corruptFrom(r, t);
    radios[r].alive = true;
    radios[r].listening = false;
    radios[r].tx_until = 0;
    n.boot_at = t;
    n.booting = true;
    n.ready_at = t + RADIO_RESET_MS;
    n.next_at = n.ready_at;
    n.waking = false;
    n.radio_awake = false;
    n.series_len = 0;
    n.parent_rssi = null;
    n.parent_rssi_from = 0;
    n.known_root = null;
    n.rng_state = 0;
}

fn finishBoot(n: *Node, t: u64) void {
    const addr = radios[n.radio].addr;
    n.booting = false;
    n.radio_awake = true;
    radios[n.radio].listening = true;
    n.ygg = .{
        .read_bytes_fn = nodeRead,
        .write_bytes_fn = nodeWrite,
        .result_cb = onNodePacket,
        .address = addr,
        .clock = clock,
        .neighbor_lost_cb = onNodeLost,
        .root_timeout_ms = 6 * cfg.period_ms,
        .max_retries = 10,
        .power = power(),
        .topology_flooding = false,
        .topology_reporting = true,
        .outgoing_packets = .{ .slots = undefined, .tx_buffers = undefined },
    };
    for (0..ygg.MessageQueue.MAX_NEIGHBORS) |slot| n.ygg.outgoing_packets.clearSlot(slot);
    n.ygg.buffer = &n.rx_buf;
    n.next_sample = localTime(n, t) +% nodeRandom(n, cfg.sample_ms);
    status(addr, .booted, 0, 0);
}

fn nodeRandom(n: *Node, max: u32) u32 {
    if (n.rng_state == 0) n.rng_state = (@as(u32, radios[n.radio].addr) *% 2654435761) ^ ctx_clock | 1;
    n.rng_state ^= n.rng_state << 13;
    n.rng_state ^= n.rng_state >> 17;
    n.rng_state ^= n.rng_state << 5;
    return n.rng_state % (max + 1);
}

fn nodeReceive(n: *Node, rec: *const Reception, frame: []const u8) void {
    if (n.booting or !n.radio_awake) return;
    setNodeCtx(n, rec.deliver_at);
    n.ygg.handleFrame(frame);
    if (frame.len >= NetworkPacket.BASE_HEADER_LEN) {
        n.parent_rssi = @intCast(std.math.clamp(signal(rec)[0], -128, 127));
        n.parent_rssi_from = frame[1];
    }
    n.next_at = @min(n.next_at, rec.deliver_at);
}

fn measure(n: *Node, at: u64) ?Compact {
    const cb = sample_cb orelse return null;
    var out: [3]f32 = undefined;
    if (cb(radios[n.radio].addr, at, &out) != 0) {
        status(radios[n.radio].addr, .measure_failed, 0, 0);
        return null;
    }
    return .{
        .centi_celsius = Compact.temperature(out[0]),
        .deci_hpa = Compact.pressure(out[1]),
        .centi_pct = Compact.humidity(out[2]),
    };
}

fn sample(n: *Node, t: u64) void {
    if (n.ygg.rootAddress() == null) return;
    const r = measure(n, t) orelse return;
    record(n, r, localTime(n, t));
}

fn record(n: *Node, r: Compact, at: u32) void {
    if (n.series_len == max_series) dropSamples(n, 1);
    n.series[n.series_len] = r;
    n.series_at[n.series_len] = at;
    n.series_len += 1;
}

fn dropSamples(n: *Node, k: usize) void {
    std.mem.copyForwards(Compact, n.series[0 .. n.series_len - k], n.series[k..n.series_len]);
    std.mem.copyForwards(u32, n.series_at[0 .. n.series_len - k], n.series_at[k..n.series_len]);
    n.series_len -= k;
}

fn evenlySpaced(prev: u32, next: u32) bool {
    const gap = next -% prev;
    const off = if (gap > cfg.sample_ms) gap - cfg.sample_ms else cfg.sample_ms - gap;
    return off <= cfg.sample_ms / 4;
}

fn parentLink(n: *const Node) ?Series.Link {
    const r = n.ygg.root orelse return null;
    if (n.parent_rssi_from != r.via) return null;
    return .{ .parent = r.via, .rssi = n.parent_rssi orelse return null };
}

fn flushSeries(n: *Node, t: u64) void {
    if (n.series_len == 0 or n.ygg.rootAddress() == null) return;
    const addr = radios[n.radio].addr;
    const now = localTime(n, t);
    const interval_s: u16 = @intCast(cfg.sample_ms / 1000);

    var buf: [NetworkPacket.MAX_PAYLOAD_SIZE - 1]u8 = undefined;
    var len: usize = 0;
    var start: usize = 0;
    const link = parentLink(n);
    while (start < n.series_len) {
        var end = start + 1;
        while (end < n.series_len and evenlySpaced(n.series_at[end - 1], n.series_at[end])) end += 1;
        const age_s: u16 = @intCast(@min((now -% n.series_at[end - 1]) / 1000, std.math.maxInt(u16)));
        const rec = Series.write(addr, interval_s, age_s, link, n.series[start..end], buf[len..]) catch break;
        len += rec.len;
        start = end;
    }
    if (start == 0) return;

    n.ygg.sendAppToRoot(.{ .op = .reading_series, .payload = buf[0..len] }, ygg.MessageQueue.PRIORITY_LOW) catch {
        status(addr, .send_failed, @intCast(start), 0);
        return;
    };
    status(addr, .queued, @intCast(start), @intCast(len));
    dropSamples(n, start);
}

fn startWake(n: *Node, t: u64) void {
    const start = localTime(n, t);
    const slot = n.ygg.rootAddress() != null and @as(i32, @bitCast(n.next_sample -% start)) <= @as(i32, @intCast(cfg.sample_ms / 2));
    if (slot) n.next_sample = start +% cfg.sample_ms;
    n.wake_sampling = slot;
    n.wake_start = start;
    n.wake_start_at = t;
    n.waking = true;
    n.ready_at = t + RADIO_WAKE_TOOK_MS;
    n.next_at = n.ready_at;
}

fn finishWake(n: *Node, t: u64) void {
    n.waking = false;
    n.radio_awake = true;
    radios[n.radio].listening = true;
    if (n.wake_sampling) {
        if (measure(n, n.wake_start_at)) |r| record(n, r, n.wake_start);
    }
    if (n.series_len >= samples_per_send) flushSeries(n, t);
}

fn sleepRadio(n: *Node, t: u64) void {
    if (!n.radio_awake) return;
    n.radio_awake = false;
    radios[n.radio].listening = false;
    corruptFrom(n.radio, t);
}

fn serviceWrites(n: *Node, t: u64) void {
    setNodeCtx(n, t);
    var writes: usize = 0;
    while (writes < MAX_WRITES_PER_PASS) : (writes += 1) {
        ctx_clock = localTime(n, ctx_cursor);
        const wrote = n.ygg.requestWrite() catch false;
        if (!wrote) break;
    }
    n.ready_at = ctx_cursor;
    ctx_clock = localTime(n, ctx_cursor);

    const current = n.ygg.rootAddress();
    if (current != n.known_root) {
        n.known_root = current;
        if (n.ygg.root) |r|
            status(radios[n.radio].addr, .joined, r.via, r.hops)
        else
            status(radios[n.radio].addr, .lost_root, 0, 0);
    }

    n.next_at = if (n.ygg.idleFor() == 0) ctx_cursor + NODE_LOOP_MS else ctx_cursor;
}

fn runNode(n: *Node, t: u64) void {
    if (n.booting) finishBoot(n, t);
    setNodeCtx(n, t);

    if (n.waking) {
        finishWake(n, t);
        serviceWrites(n, t);
        return;
    }

    const now = ctx_clock;
    const overdue = reached(now, n.next_sample +% cfg.sample_ms / 4);
    if (reached(now, n.next_sample) and (overdue or n.ygg.idleFor() != 0)) {
        n.next_sample +%= cfg.sample_ms;
        if (reached(now, n.next_sample)) n.next_sample = now +% cfg.sample_ms;
        sample(n, t);
    }

    if (n.ygg.idleFor() == 0) {
        if (!n.radio_awake) {
            startWake(n, t);
            return;
        }
        serviceWrites(n, t);
        return;
    }

    const idle = n.ygg.idleFor();
    const nap = @min(idle, n.next_sample -% now);
    if (n.radio_awake and idle < cfg.radio_wake_ms) {
        // the firmware spins in WFI here, only a received frame or the next sample can change anything
        n.next_at = @max(simAfter(n, t, nap), t + NODE_LOOP_MS);
        return;
    }

    sleepRadio(n, t);
    if (nap < MIN_STOP_MS) {
        n.next_at = t + NODE_LOOP_MS;
        return;
    }
    n.next_at = simAfter(n, t, nap);
}

fn hubClock(t: u64) u32 {
    return @truncate(t - hub_boot);
}

fn hubReceive(rec: *const Reception, frame: []const u8) void {
    const r = hub_radio.?;
    ctx_radio = r;
    ctx_clock = hubClock(rec.deliver_at);
    ctx_cursor = @max(rec.deliver_at, hub_ready);
    const s = signal(rec);
    ctx_rssi = s[0];
    ctx_snr = s[1];
    ygg_set_time(ctx_clock);
    _ = ygg_feed(frame.ptr, frame.len);
    hub_next = @min(hub_next, rec.deliver_at);
}

fn announceDelay() u64 {
    return ROOT_ANNOUNCE_PERIOD_MS - ROOT_ANNOUNCE_JITTER_MS + nextRandom() % (2 * ROOT_ANNOUNCE_JITTER_MS + 1);
}

fn runHub(t: u64) void {
    ctx_radio = hub_radio.?;
    ctx_cursor = t;
    ctx_clock = hubClock(t);
    ygg_set_time(ctx_clock);
    if (t >= hub_announce_at) {
        ygg_announce_root();
        hub_announce_at = t + announceDelay();
    }
    var writes: usize = 0;
    while (writes < MAX_HUB_WRITES) : (writes += 1) {
        if (ygg_request_write() != 1) break;
        ctx_clock = hubClock(ctx_cursor);
        ygg_set_time(ctx_clock);
    }
    hub_ready = ctx_cursor;
    hub_next = @max(t + HUB_LOOP_MS, hub_ready);
}

fn nodeDue(n: *const Node) u64 {
    return @max(n.next_at, n.ready_at);
}

export fn ysim_init(config: *const Config, on_sample: ?SampleFn, on_deliver: ?DeliverFn, on_status: ?StatusFn) c_int {
    if (config.spreading_factor < 7 or config.spreading_factor > 12) return -1;
    if (config.coding_rate < 1 or config.coding_rate > 4) return -1;
    if (config.period_ms == 0 or config.period_ms % ygg.power.PERIOD_UNIT_MS != 0) return -2;
    if (config.sample_ms == 0 or config.sample_ms % (Series.INTERVAL_UNIT_S * 1000) != 0 or
        config.sample_ms > @as(u32, Series.MAX_INTERVAL_S) * 1000) return -3;

    cfg = config.*;
    radio_params = .{
        .spreading_factor = @intCast(cfg.spreading_factor),
        .bandwidth_hz = cfg.bandwidth_hz,
        .coding_rate = @intCast(cfg.coding_rate),
        .preamble = cfg.preamble,
        .uart_baud = 115_200,
    };
    samples_per_send = @max(cfg.period_ms / cfg.sample_ms, 1);
    max_series = @min(@max(2 * samples_per_send, 4), MAX_SERIES_CAP);
    sample_cb = on_sample;
    deliver_cb = on_deliver;
    status_cb = on_status;
    rng = cfg.seed;
    num_radios = 0;
    num_receptions = 0;
    hub_radio = null;
    sim_now = 0;
    radios = @splat(.{});
    is_node = @splat(false);
    counters = @splat(0);
    for (&loss_db) |*row| row.* = @splat(UNHEARD_DB);
    return 0;
}

fn addRadio(addr: Address) ?usize {
    if (num_radios == MAX_RADIOS or addr == NetworkPacket.BROADCAST_ADDR) return null;
    for (radios[0..num_radios]) |r| {
        if (r.addr == addr) return null;
    }
    const r = num_radios;
    num_radios += 1;
    radios[r] = .{ .addr = addr };
    return r;
}

export fn ysim_add_hub(addr: Address, at_ms: u64, root_beacon_ms: u32, max_children: u32, root_seq: u16) c_int {
    if (hub_radio != null) return -1;
    const r = addRadio(addr) orelse return -1;
    hub_radio = r;
    radios[r].alive = true;
    radios[r].listening = true;
    hub_boot = at_ms;
    hub_next = at_ms;
    hub_ready = at_ms;
    hub_announce_at = at_ms;
    ctx_radio = r;
    ygg_set_time(0);
    ygg_init(addr, true, hubWrite, onHubPacket, onHubLost);
    ygg_configure_power(0, cfg.spreading_factor, cfg.bandwidth_hz, cfg.coding_rate, cfg.preamble);
    ygg_set_root_seq(root_seq);
    ygg_set_root_beacon(root_beacon_ms);
    ygg_set_max_children(max_children);
    return @intCast(r);
}

export fn ysim_add_node(addr: Address, boot_ms: u64, drift_ppm: f32) c_int {
    const r = addRadio(addr) orelse return -1;
    is_node[r] = true;
    const n = &nodes[r];
    n.radio = r;
    n.drift_ppm = drift_ppm;
    bootNode(n, boot_ms);
    return @intCast(r);
}

export fn ysim_set_loss(a: usize, b: usize, db: f32) void {
    if (a >= num_radios or b >= num_radios) return;
    loss_db[a][b] = db;
    loss_db[b][a] = db;
}

export fn ysim_set_attenuation(r: usize, db: f32) void {
    if (r < num_radios) radios[r].attenuation_db = db;
}

export fn ysim_set_alive(r: usize, alive: bool) void {
    if (r >= num_radios or radios[r].alive == alive) return;
    if (!alive) {
        radios[r].alive = false;
        radios[r].listening = false;
        corruptFrom(r, sim_now);
        return;
    }
    if (is_node[r]) bootNode(&nodes[r], sim_now) else {
        radios[r].alive = true;
        radios[r].listening = true;
    }
}

export fn ysim_now() u64 {
    return sim_now;
}

export fn ysim_counter(c: u8) u64 {
    if (c >= counters.len) return 0;
    return counters[c];
}

export fn ysim_node_info(r: usize, out: *[3]i32) bool {
    if (r >= num_radios or !is_node[r] or !radios[r].alive or nodes[r].booting) return false;
    const n = &nodes[r];
    out[0] = if (n.ygg.root) |root| root.via else -1;
    out[1] = if (n.ygg.root) |root| root.hops else -1;
    out[2] = @intCast(n.ygg.forwarding_table.num_registered_output_map);
    return true;
}

export fn ysim_run_until(target: u64) void {
    while (true) {
        var next = target;
        if (hub_radio) |r| {
            if (radios[r].alive) next = @min(next, @max(hub_next, hub_ready));
        }
        for (0..num_radios) |r| {
            if (is_node[r] and radios[r].alive) next = @min(next, nodeDue(&nodes[r]));
        }
        for (receptions[0..num_receptions]) |rec| next = @min(next, rec.deliver_at);
        sim_now = @max(sim_now, next);

        deliverDue();

        if (hub_radio) |r| {
            if (radios[r].alive and sim_now >= @max(hub_next, hub_ready)) runHub(sim_now);
        }

        for (0..num_radios) |r| {
            if (!is_node[r]) continue;
            const n = &nodes[r];
            var runs: usize = 0;
            while (radios[r].alive and sim_now >= nodeDue(n)) : (runs += 1) {
                if (runs == MAX_RUNS_PER_MS) {
                    n.next_at = sim_now + NODE_LOOP_MS;
                    break;
                }
                runNode(n, sim_now);
            }
        }

        if (next >= target) break;
    }
}
