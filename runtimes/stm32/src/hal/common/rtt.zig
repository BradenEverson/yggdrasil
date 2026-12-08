const std = @import("std");

const UP_SIZE: u32 = 1024;
const ID = "SEGGER RTT";

const Buffer = extern struct {
    name: [*:0]const u8,
    buf: [*]u8,
    size: u32,
    wr_off: u32,
    rd_off: u32,
    flags: u32,
};

const ControlBlock = extern struct {
    id: [16]u8,
    max_up: i32,
    max_down: i32,
    up: [1]Buffer,
    down: [1]Buffer,
};

var up_buf: [UP_SIZE]u8 = undefined;
var down_buf: [16]u8 = undefined;

export var _SEGGER_RTT: ControlBlock = undefined;

var pb: [128]u8 = undefined;

fn cb() *volatile ControlBlock {
    return &_SEGGER_RTT;
}

pub fn init() void {
    const c = cb();
    c.max_up = 1;
    c.max_down = 1;
    c.up[0] = .{ .name = "Terminal", .buf = &up_buf, .size = UP_SIZE, .wr_off = 0, .rd_off = 0, .flags = 0 };
    c.down[0] = .{ .name = "Terminal", .buf = &down_buf, .size = down_buf.len, .wr_off = 0, .rd_off = 0, .flags = 0 };
    asm volatile ("dmb" ::: .{ .memory = true });
    var i: usize = ID.len;
    while (i < c.id.len) : (i += 1) c.id[i] = 0;
    i = ID.len;
    while (i > 0) {
        i -= 1;
        c.id[i] = ID[i];
    }
    asm volatile ("dmb" ::: .{ .memory = true });
}

pub fn writeStr(str: []const u8) void {
    const up = &cb().up[0];
    var wr = up.wr_off;
    const rd = up.rd_off;
    var free = (rd +% UP_SIZE -% wr -% 1) % UP_SIZE;
    for (str) |c| {
        if (free == 0) break;
        up_buf[wr] = c;
        wr = (wr + 1) % UP_SIZE;
        free -= 1;
    }
    asm volatile ("dmb" ::: .{ .memory = true });
    up.wr_off = wr;
}

pub fn print(comptime fmt: []const u8, args: anytype) void {
    const s = std.mem.print(pb[0..], fmt, args) catch return;
    writeStr(s);
}
