const hal = @import("../hal.zig");
const bme688 = @import("../drivers/bme688.zig");
const Pin = hal.gpio.Pin;

pub const sysclk_hz: u32 = 16_000_000;

pub const lora_uart: hal.uart.Uart = .usart2;
pub const lora_tx: Pin = .{ .port = .a, .num = 2 };
pub const lora_rx: Pin = .{ .port = .a, .num = 3 };
pub const lora_swap = true;
pub const lora_nrst: ?Pin = .{ .port = .a, .num = 4 };

pub const sensor_i2c: hal.i2c.I2c = .i2c1;
pub const sensor_scl: Pin = .{ .port = .a, .num = 9 };
pub const sensor_sda: Pin = .{ .port = .a, .num = 10 };
pub const sensor_addr: u7 = bme688.ADDR_LOW;

pub const swd_pins = [_]Pin{
    .{ .port = .a, .num = 13 },
    .{ .port = .a, .num = 14 },
};
