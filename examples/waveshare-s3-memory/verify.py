# SPDX-License-Identifier: MIT
"""Run the local release emulator against the built memory diagnostic."""
import os
from pathlib import Path
import subprocess
import sys

here = Path(__file__).resolve().parent
fw = here / ".pio/build/memory"
binary = here.parents[1] / "target/release/esp32sim"
rom = Path(os.environ["ESP32SIM_ROM_DIR"]) / "esp32s3_rev0_rom.elf"


def run(seconds, *extra):
    result = subprocess.run([
        binary, "--board", "waveshare-esp32-s3-lcd-1.47", "--boot", "rom",
        "--rom", rom, "--no-dump", "--console", "uart0",
        "--bootloader", fw / "bootloader.bin", "--ptable", fw / "partitions.bin",
        "--app", fw / "firmware.bin", "--max-seconds", seconds, *extra,
    ], capture_output=True, text=True, timeout=90)
    print(result.stdout, end="")
    print(result.stderr, end="", file=sys.stderr)
    result.check_returncode()
    if "Guru Meditation" in result.stdout:
        raise SystemExit("Unexpected firmware panic")
    return result.stdout.splitlines(), result.stderr


checks = [
    "M1 flash physical=16777216 visible=16777216",
    "M1 flash tail=ffffffff limit=rejected",
    "M1 PSRAM detected=8388608",
    "M1 PSRAM allocated=7340032 endpoints=224",
    "M1 PASS",
]
lines, events = run("5")
expected = ["M1 START reset=1", *checks, "M1 RESTART",
            "M1 START reset=3", *checks, "M1 REBOOT PASS"]
if ([line for line in lines if line.startswith("M1 ")] != expected
        or sum(line.startswith("ESP-ROM:esp32s3-") for line in lines) != 2
        or sum("SPI_FAST_FLASH_BOOT" in line for line in lines) != 2
        or events.count("[emu] chip reset at") != 1):
    raise SystemExit("Unexpected ROM, reset or memory results")

print("Negative control with 4 MiB PSRAM (capacity failure expected)")
lines, _ = run("0.05", "--psram-mb", "4")
if [line for line in lines if line.startswith("M1 ")] != [
        "M1 START reset=1", *checks[:2], "M1 PSRAM detected=4194304", "M1 FAIL PSRAM capacity"]:
    raise SystemExit("Negative control did not reject the smaller memory")
print("Verified both boots and negative control")
