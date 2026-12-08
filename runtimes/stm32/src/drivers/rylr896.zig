//! RYLR896 LoRA module API

const std = @import("std");
const hal = @import("../hal.zig");

uart: hal.uart.Uart,
rx_buffer: []u8,
tx_buffer: []u8,
nrst: ?hal.gpio.Pin = null,
timeout_ms: u32 = 5000,
line_state: LineState = .text,
line_len: usize = 0,
rcv_remaining: usize = 0,

inbox: [INBOX_SIZE]u8 = undefined,
inbox_head: u32 = 0,
inbox_tail: u32 = 0,
inbox_commit: u32 = 0,
inbox_frame_start: u32 = 0,
inbox_frame_ok: bool = false,
inbox_dropped: u32 = 0,

params: ?Parameters = null,
power_dbm: ?u4 = null,
last_wake: WakeTiming = .{},

received: u32 = 0,
last_rx: [FRAME_PEEK]u8 = undefined,
last_rx_len: usize = 0,
rx_index: usize = 0,
last_rssi: i16 = 0,
last_snr: i16 = 0,
rcv_complete: bool = false,
trailer_field: u8 = 0,
trailer_value: i16 = 0,
trailer_negative: bool = false,

const Self = @This();

pub const RylrError = error{
    NoEnter,
    HeadNotAT,
    NoEquals,
    UnknownCommand,
    TxOverTimes,
    RxOverTimes,
    CrcError,
    TxGreaterThan240,
    UnknownError,
    Timeout,
    BufferTooSmall,
};

const INBOX_SIZE: u32 = 256;

const LineState = enum { text, rcv_addr, rcv_len, rcv_data, rcv_trailer };

const Response = union(enum) {
    ok,
    ready,
    err: RylrError,
    other,
};

pub const Bandwidth = enum(u4) {
    khz7_8 = 0,
    khz10_4 = 1,
    khz15_6 = 2,
    khz20_8 = 3,
    khz31_25 = 4,
    khz41_7 = 5,
    khz62_5 = 6,
    khz125 = 7,
    khz250 = 8,
    khz500 = 9,

    pub fn fromHz(hz: u32) Bandwidth {
        return switch (hz) {
            7_800 => .khz7_8,
            10_400 => .khz10_4,
            15_600 => .khz15_6,
            20_800 => .khz20_8,
            31_250 => .khz31_25,
            41_700 => .khz41_7,
            62_500 => .khz62_5,
            250_000 => .khz250,
            500_000 => .khz500,
            else => .khz125,
        };
    }
};

pub const WakeTiming = struct {
    attempts: u32 = 0,
    at_ms: u32 = 0,
    params_ms: u32 = 0,
    power_ms: u32 = 0,
};

pub const Parameters = struct {
    spreading_factor: u4 = 7,
    bandwidth: Bandwidth = .khz125,
    coding_rate: u3 = 1,
    preamble: u8 = 4,
};

const WAKE_READY_TIMEOUT_MS: u32 = 250;
const NRST_PULSE_MS: u32 = 100;
const WAKE_ATTEMPTS: u32 = 4;
pub const FRAME_PEEK: usize = 18;

pub fn initResetPin(self: *Self) void {
    const pin = self.nrst orelse return;
    hal.gpio.enable(pin.port);
    hal.gpio.set(pin.port, pin.num);
    hal.gpio.output(pin.port, pin.num);
}

pub fn reset(self: *Self) void {
    self.line_state = .text;
    self.line_len = 0;
    self.endFrame(false);
    if (self.nrst) |pin| {
        hal.gpio.reset(pin.port, pin.num);
        hal.timer.delayMs(NRST_PULSE_MS);
        hal.gpio.set(pin.port, pin.num);
    } else {
        hal.uart.writeStr(self.uart, "AT+RESET\r\n");
    }
}

pub fn poll(self: *Self) void {
    while (self.inbox_head -% self.inbox_tail < INBOX_SIZE) {
        const byte = hal.uart.tryReadByte(self.uart) orelse break;
        _ = self.feed(byte);
    }
}

pub fn pending(self: *Self) bool {
    self.poll();
    return self.inbox_commit != self.inbox_tail;
}

pub fn read(self: *Self, buf: []u8) []u8 {
    self.poll();
    if (self.inbox_commit == self.inbox_tail)
        return buf[0..0];

    const len: usize = self.inbox[self.inbox_tail % INBOX_SIZE];
    self.inbox_tail +%= 1;
    defer self.inbox_tail +%= @intCast(len);

    if (len > buf.len) {
        self.inbox_dropped +%= 1;
        return buf[0..0];
    }

    for (0..len) |i| buf[i] = self.inbox[(self.inbox_tail +% @as(u32, @intCast(i))) % INBOX_SIZE];
    return buf[0..len];
}

fn beginFrame(self: *Self, len: usize) void {
    self.inbox_head = self.inbox_commit;
    self.inbox_frame_start = self.inbox_head;
    const free = INBOX_SIZE - (self.inbox_head -% self.inbox_tail);
    self.inbox_frame_ok = len <= std.math.maxInt(u8) and len + 1 <= free;
    if (!self.inbox_frame_ok) {
        self.inbox_dropped +%= 1;
        return;
    }
    self.inbox[self.inbox_head % INBOX_SIZE] = @intCast(len);
    self.inbox_head +%= 1;
}

fn pushInbox(self: *Self, byte: u8) void {
    if (!self.inbox_frame_ok) return;
    self.inbox[self.inbox_head % INBOX_SIZE] = byte;
    self.inbox_head +%= 1;
}

fn endFrame(self: *Self, complete: bool) void {
    if (complete and self.inbox_frame_ok)
        self.inbox_commit = self.inbox_head
    else
        self.inbox_head = self.inbox_commit;
    self.inbox_frame_ok = false;
}

fn feed(self: *Self, byte: u8) ?Response {
    switch (self.line_state) {
        .text => {
            if (self.line_len == 0 and byte != '+')
                return null;

            if (self.line_len < self.rx_buffer.len) {
                self.rx_buffer[self.line_len] = byte;
                self.line_len += 1;
            }

            if (self.line_len == "+RCV=".len and std.mem.eql(u8, self.rx_buffer[0..self.line_len], "+RCV=")) {
                self.line_state = .rcv_addr;
                self.line_len = 0;
                return null;
            }

            if (byte == '\n') {
                const line = self.rx_buffer[0..self.line_len];
                self.line_len = 0;
                return classify(line);
            }
        },
        .rcv_addr => {
            if (byte == ',') {
                self.line_state = .rcv_len;
                self.rcv_remaining = 0;
            }
        },
        .rcv_len => {
            if (byte == ',') {
                self.last_rx_len = self.rcv_remaining;
                self.rx_index = 0;
                self.beginFrame(self.rcv_remaining);
                if (self.rcv_remaining == 0) {
                    self.startTrailer(false);
                } else {
                    self.line_state = .rcv_data;
                }
            } else if (byte >= '0' and byte <= '9' and self.rcv_remaining < 1000) {
                self.rcv_remaining = self.rcv_remaining * 10 + (byte - '0');
            } else if (byte == '\n') {
                self.line_state = .text;
            } else {
                self.startTrailer(false);
            }
        },
        .rcv_data => {
            if (self.rx_index < FRAME_PEEK) self.last_rx[self.rx_index] = byte;
            self.rx_index += 1;
            self.pushInbox(byte);
            self.rcv_remaining -= 1;
            if (self.rcv_remaining == 0)
                self.startTrailer(true);
        },
        .rcv_trailer => self.feedTrailer(byte),
    }

    return null;
}

fn startTrailer(self: *Self, complete: bool) void {
    self.line_state = .rcv_trailer;
    self.rcv_complete = complete;
    self.trailer_field = 0;
    self.trailer_value = 0;
    self.trailer_negative = false;
}

fn feedTrailer(self: *Self, byte: u8) void {
    switch (byte) {
        ',', '\n' => {
            const value = if (self.trailer_negative) -self.trailer_value else self.trailer_value;
            switch (self.trailer_field) {
                1 => self.last_rssi = value,
                2 => self.last_snr = value,
                else => {},
            }
            self.trailer_field +|= 1;
            self.trailer_value = 0;
            self.trailer_negative = false;

            if (byte == '\n') {
                self.line_state = .text;
                if (self.rcv_complete) self.received +%= 1;
                self.endFrame(self.rcv_complete);
                self.rcv_complete = false;
            }
        },
        '-' => self.trailer_negative = true,
        '0'...'9' => {
            if (self.trailer_value < 1000)
                self.trailer_value = self.trailer_value * 10 + (byte - '0');
        },
        else => {},
    }
}

fn classify(line: []const u8) Response {
    if (std.mem.startsWith(u8, line, "+OK"))
        return .ok;

    if (std.mem.startsWith(u8, line, "+READY"))
        return .ready;

    if (std.mem.startsWith(u8, line, "+ERR=")) {
        const code_str = std.mem.trimEnd(u8, line["+ERR=".len..], "\r\n");
        const code = std.fmt.parseInt(u8, code_str, 10) catch return .{ .err = RylrError.UnknownError };
        return .{ .err = switch (code) {
            1 => RylrError.NoEnter,
            2 => RylrError.HeadNotAT,
            3 => RylrError.NoEquals,
            4 => RylrError.UnknownCommand,
            10 => RylrError.TxOverTimes,
            11 => RylrError.RxOverTimes,
            12 => RylrError.CrcError,
            13 => RylrError.TxGreaterThan240,
            else => RylrError.UnknownError,
        } };
    }

    return .other;
}

fn send(self: *Self, msg: []const u8) RylrError!void {
    return self.command(msg, self.timeout_ms);
}

fn command(self: *Self, msg: []const u8, timeout_ms: u32) RylrError!void {
    self.poll();
    hal.uart.writeStr(self.uart, msg);
    return self.awaitReply(timeout_ms, false);
}

fn awaitReply(self: *Self, timeout_ms: u32, accept_ready: bool) RylrError!void {
    const start = hal.timer.millis();
    while (hal.timer.millis() -% start < timeout_ms) {
        const byte = hal.uart.tryReadByte(self.uart) orelse continue;
        switch (self.feed(byte) orelse continue) {
            .ok => return,
            .ready => if (accept_ready) return,
            .err => |e| if (!accept_ready) return e,
            .other => {},
        }
    }

    return RylrError.Timeout;
}

pub fn sleep(self: *Self) RylrError!void {
    try self.send("AT+MODE=1\r\n");
    hal.uart.flush(self.uart);
}

pub fn wake(self: *Self) RylrError!void {
    self.line_state = .text;
    self.line_len = 0;
    self.endFrame(false);

    self.last_wake = .{};
    const start = hal.timer.millis();

    var attempt: u32 = 0;
    while (attempt < WAKE_ATTEMPTS) : (attempt += 1) {
        self.last_wake.attempts = attempt + 1;
        self.line_len = 0;
        hal.uart.writeStr(self.uart, "AT\r\n");
        self.awaitReply(WAKE_READY_TIMEOUT_MS, true) catch continue;
        self.last_wake.at_ms = hal.timer.millis() -% start;
        self.line_len = 0;
        self.restore() catch continue;
        return;
    }

    return RylrError.Timeout;
}

fn restore(self: *Self) RylrError!void {
    self.last_wake.params_ms = 0;
    self.last_wake.power_ms = 0;

    if (self.params) |params| {
        const start = hal.timer.millis();
        try self.setParameters(params);
        self.last_wake.params_ms = hal.timer.millis() -% start;
    }

    if (self.power_dbm) |dbm| {
        const start = hal.timer.millis();
        try self.setPower(dbm);
        self.last_wake.power_ms = hal.timer.millis() -% start;
    }
}

pub fn setParameters(self: *Self, params: Parameters) RylrError!void {
    const msg = std.mem.print(
        self.tx_buffer,
        "AT+PARAMETER={},{},{},{}\r\n",
        .{ params.spreading_factor, @backingInt(params.bandwidth), params.coding_rate, params.preamble },
    ) catch return RylrError.BufferTooSmall;

    try self.send(msg);
    self.params = params;
}

pub fn setPower(self: *Self, dbm: u4) RylrError!void {
    const msg = std.mem.print(
        self.tx_buffer,
        "AT+CRFOP={}\r\n",
        .{dbm},
    ) catch return RylrError.BufferTooSmall;

    try self.send(msg);
    self.power_dbm = dbm;
}

pub fn setNetwork(self: *Self, net: u16) RylrError!void {
    const msg = std.mem.print(
        self.tx_buffer,
        "AT+NETWORKID={}\r\n",
        .{net},
    ) catch return RylrError.BufferTooSmall;

    try self.send(msg);
}

pub fn setAddr(self: *Self, addr: u16) RylrError!void {
    const msg = std.mem.print(
        self.tx_buffer,
        "AT+ADDRESS={}\r\n",
        .{addr},
    ) catch return RylrError.BufferTooSmall;

    try self.send(msg);
}

pub fn sendString(self: *Self, to: u16, message: []const u8) RylrError!void {
    const msg = std.mem.print(
        self.tx_buffer,
        "AT+SEND={},{},{s}\r\n",
        .{ to, message.len, message },
    ) catch return RylrError.BufferTooSmall;

    try self.send(msg);
}

pub fn sendData(self: *Self, to: u16, data: []const u8) RylrError!void {
    const header = std.mem.print(
        self.tx_buffer,
        "AT+SEND={},{},",
        .{ to, data.len },
    ) catch return RylrError.BufferTooSmall;

    const total_len = header.len + data.len + 2;
    if (total_len > self.tx_buffer.len) return RylrError.BufferTooSmall;

    @memcpy(self.tx_buffer[header.len..][0..data.len], data);

    self.tx_buffer[header.len + data.len] = '\r';
    self.tx_buffer[header.len + data.len + 1] = '\n';

    try self.send(self.tx_buffer[0..total_len]);
}
