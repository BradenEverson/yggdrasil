const std = @import("std");

pub fn build(b: *std.Build) void {
    const target = b.standardTargetOptions(.{});
    const optimize = b.standardOptimizeOption(.{ .preferred_optimize_mode = .ReleaseSafe });

    const node_ygg = b.dependency("yggdrasil", .{
        .target = target,
        .optimize = optimize,
        .max_neighbors = b.option(usize, "max_neighbors", "Neighbor slots per simulated node, matches the stm32 runtime") orelse 16,
        .max_queue_length = b.option(usize, "max_queue_length", "Queued packets per neighbor on simulated nodes (u073 uses 4)") orelse 4,
    });

    const lib = b.addLibrary(.{
        .name = "yggsim",
        .linkage = .dynamic,
        .root_module = b.createModule(.{
            .root_source_file = b.path("src/sim.zig"),
            .target = target,
            .optimize = optimize,
            .imports = &.{
                .{ .name = "yggdrasil", .module = node_ygg.module("yggdrasil") },
            },
        }),
    });
    // The hub runs on libyggdrasil.so (zig build clib in yggdrasil/), loaded by simulate.py first
    lib.linker_allow_shlib_undefined = true;
    b.installArtifact(lib);
}
