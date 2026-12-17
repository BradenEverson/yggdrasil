#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
ELF="${1:-zig-out/yggdrasil.elf}"
CHIP="${CHIP:-STM32U073CBTx}"

if ! command -v probe-rs >/dev/null; then
    echo "probe-rs not found: cargo install probe-rs-tools --locked" >&2
    exit 1
fi

if [[ ! -f "$ELF" ]]; then
    echo "$ELF missing: run 'zig build --release -Dchip=u073' with the options you flashed" >&2
    exit 1
fi

if [[ -f zig-out/yggdrasil.bin ]] && command -v arm-none-eabi-objcopy >/dev/null; then
    tmp=$(mktemp)
    arm-none-eabi-objcopy -O binary "$ELF" "$tmp"
    cmp -s "$tmp" zig-out/yggdrasil.bin || echo "warning: $ELF does not match zig-out/yggdrasil.bin" >&2
    rm -f "$tmp"
fi

if grep -qi microsoft /proc/version 2>/dev/null && ! probe-rs list 2>/dev/null | grep -qi st-link; then
    usbipd="$(command -v usbipd.exe || true)"
    [[ -z "$usbipd" && -x "/mnt/c/Program Files/usbipd-win/usbipd.exe" ]] && usbipd="/mnt/c/Program Files/usbipd-win/usbipd.exe"
    if [[ -z "$usbipd" ]]; then
        echo "No ST-Link visible and usbipd-win is not installed." >&2
        echo "In Windows: winget install usbipd, then (admin) usbipd bind --busid <BUSID>" >&2
        exit 1
    fi
    busid="${BUSID:-$("$usbipd" list | tr -d '\r' | awk '/0483:/ && /ST-?Link/i {print $1; exit}')}"
    if [[ -z "$busid" ]]; then
        echo "No ST-Link found in 'usbipd list'. Is it plugged in?" >&2
        exit 1
    fi
    echo "Attaching ST-Link $busid to WSL..."
    "$usbipd" attach --wsl --busid "$busid" || {
        echo "Attach failed. If not yet bound, run in admin PowerShell: usbipd bind --busid $busid" >&2
        exit 1
    }
    sleep 2
fi

exec probe-rs attach --chip "$CHIP" "$ELF"
