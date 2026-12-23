# SPDX-License-Identifier: MIT
"""Run the M3 peripheral diagnostic (WS2812B RMT LED, BOOT, RESET, ROM SYNC)."""
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
FW = HERE / ".pio/build/periph"
BIN = HERE.parents[1] / "target/release/esp32sim"
ROM = Path(os.environ["ESP32SIM_ROM_DIR"]) / "esp32s3_rev0_rom.elf"

STEPS = [
    ("red", (255, 0, 0)),
    ("green", (0, 255, 0)),
    ("blue", (0, 0, 255)),
    ("cyan", (0, 255, 255)),
    ("magenta", (255, 0, 255)),
    ("yellow", (255, 255, 0)),
    ("white", (255, 255, 255)),
    ("dim_red", (16, 0, 0)),
    ("mixed", (32, 96, 160)),
    ("min_nz", (1, 2, 3)),
    ("off", (0, 0, 0)),
    ("retain", (42, 84, 168)),
]


def run_emu(args, timeout=60):
    cmd = [
        BIN, "--board", "waveshare-esp32-s3-lcd-1.47", "--boot", "rom",
        "--rom", ROM, "--no-dump", "--console", "uart0",
        "--bootloader", FW / "bootloader.bin", "--ptable", FW / "partitions.bin",
        "--app", FW / "firmware.bin", *args,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if "Guru Meditation" in res.stdout:
        raise SystemExit(f"Panic:\n{res.stdout}\n{res.stderr}")
    return res


def parse_led(stderr):
    m = re.search(r"led \[(\d+), (\d+), (\d+)\] \((\d+) updates\)", stderr)
    if not m:
        raise SystemExit(f"No LED report line found:\n{stderr}")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))), int(m.group(4))


def verify_led_steps():
    for idx, (name, want_rgb) in enumerate(STEPS, 1):
        res = run_emu(["--max-seconds", "5", "--exit-on", f"M3 LED:{name}="])
        res.check_returncode()
        got_rgb, updates = parse_led(res.stderr)
        if got_rgb != want_rgb or updates != idx:
            raise SystemExit(f"FAIL LED {name}: got rgb={got_rgb} updates={updates}, want {want_rgb} updates={idx}")
        if "[emu] rmt tx" not in res.stderr:
            raise SystemExit(f"FAIL LED {name}: missing RMT TX counter")
        print(f"PASS led:{name} rgb={got_rgb} updates={updates}")


def verify_boot_and_sw_reset():
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
        # Hold BOOT during first runtime window, release, then press and hold across ESP.restart().
        f.write("0.38 press boot 80\n")
        f.write("0.55 gpio boot 0\n")
        script_path = Path(f.name)
    try:
        res = run_emu(["--max-seconds", "5", "--script", script_path, "--exit-on", "M3 REBOOT HOLD"])
        res.check_returncode()
    finally:
        script_path.unlink(missing_ok=True)

    boots = [l for l in res.stdout.splitlines() if "boot:" in l]
    if len(boots) != 2:
        raise SystemExit(f"Expected 2 ROM boot banners, got: {boots}")
    if "rst:0x1 (POWERON),boot:0xb (SPI_FAST_FLASH_BOOT)" not in boots[0]:
        raise SystemExit(f"Unexpected initial boot banner: {boots[0]}")
    if "rst:0xc (RTC_SW_CPU_RST),boot:0xb (SPI_FAST_FLASH_BOOT)" not in boots[1]:
        raise SystemExit(f"SW reset must keep latched boot:0xb even with BOOT held: {boots[1]}")

    events = [l.strip() for l in res.stdout.splitlines() if l.startswith("M3 BOOT")]
    if events != ["M3 BOOT_INIT:HIGH", "M3 BOOT:LOW", "M3 BOOT:HIGH", "M3 BOOT:LOW"]:
        raise SystemExit(f"Unexpected BOOT events: {events}")

    got_rgb, updates = parse_led(res.stderr)
    if got_rgb != (42, 84, 168) or updates != len(STEPS):
        raise SystemExit(f"FAIL LED retention across SW reset: got {got_rgb} updates={updates}")
    if "boot=pressed" not in res.stderr:
        raise SystemExit(f"Expected boot=pressed in final report:\n{res.stderr}")
    print("PASS boot_and_sw_reset: flash boot 0xb, runtime press/release, SW reset keeps 0xb and LED [42, 84, 168]")


def slip_encode(payload):
    out = bytearray([0xC0])
    for b in payload:
        if b == 0xC0:
            out.extend([0xDB, 0xDC])
        elif b == 0xDB:
            out.extend([0xDB, 0xDD])
        else:
            out.append(b)
    out.append(0xC0)
    return bytes(out)


def verify_rom_download_sync():
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
        f.write("0 gpio boot 0\n")
        f.write("0.08 release boot\n")
        script_path = Path(f.name)

    try:
        # 1. Confirm ROM banner and that releasing BOOT leaves ROM in download mode.
        banner = run_emu(["--script", script_path, "--max-seconds", "0.2"])
        banner.check_returncode()
        if "boot:0x3 (DOWNLOAD(USB/UART0))" not in banner.stdout:
            raise SystemExit(f"Expected DOWNLOAD(USB/UART0) boot:0x3:\n{banner.stdout}\n{banner.stderr}")
        if "waiting for download" not in banner.stdout:
            raise SystemExit(f"Expected waiting for download prompt:\n{banner.stdout}\n{banner.stderr}")
        if "boot=released" not in banner.stderr:
            raise SystemExit(f"Expected boot=released after release in download mode:\n{banner.stderr}")

        # 2. Confirm live UART0 SLIP SYNC response via --uart-tcp + --realtime.
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]

        cmd = [
            BIN, "--board", "waveshare-esp32-s3-lcd-1.47", "--boot", "rom",
            "--rom", ROM, "--no-dump", "--console", "uart0", "--realtime",
            "--bootloader", FW / "bootloader.bin", "--ptable", FW / "partitions.bin",
            "--app", FW / "firmware.bin", "--script", script_path,
            "--uart-tcp", f"127.0.0.1:{port}", "--max-seconds", "1.5",
        ]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        sync_ok = False
        rx = bytearray()
        try:
            sock = None
            for _ in range(100):
                try:
                    sock = socket.create_connection(("127.0.0.1", port), timeout=1.0)
                    break
                except OSError:
                    time.sleep(0.01)
            if sock is None:
                raise SystemExit("Could not connect to --uart-tcp ROM download socket")
            with sock:
                sock.settimeout(0.2)
                sync_data = b"\x07\x07\x12\x20" + (b"\x55" * 32)
                pkt = slip_encode(struct.pack("<BBHI", 0x00, 0x08, len(sync_data), 0) + sync_data)
                for _ in range(5):
                    time.sleep(0.1)
                    sock.sendall(pkt)
                    try:
                        chunk = sock.recv(4096)
                        if chunk:
                            rx.extend(chunk)
                    except socket.timeout:
                        pass
                    if b"\xC0\x01\x08\x04\x00\x07\x07\x12\x20\x00\x00\x00\x00\xC0" in rx:
                        sync_ok = True
                        break
            out, err = proc.communicate(timeout=15)
        finally:
            if proc.poll() is None:
                proc.kill()
                out, err = proc.communicate()
    finally:
        script_path.unlink(missing_ok=True)

    if not sync_ok:
        raise SystemExit(f"Did not receive valid UART0 ROM SYNC response ({len(rx)} bytes):\n{err}")
    print("PASS rom_download_sync: boot:0x3 DOWNLOAD(USB/UART0), stayed after BOOT release, UART0 SLIP SYNC ok")


def main():
    verify_led_steps()
    verify_boot_and_sw_reset()
    verify_rom_download_sync()
    print("All M3 peripheral verification checks PASSED")


if __name__ == "__main__":
    main()
