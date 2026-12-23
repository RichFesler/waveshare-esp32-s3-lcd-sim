# SPDX-License-Identifier: MIT
"""Run the M2 display diagnostic firmware and pixel-verify every stage."""
import os
from pathlib import Path
import struct
import subprocess
import sys
import zlib

HERE = Path(__file__).resolve().parent
FW = HERE / ".pio/build/display"
BIN = HERE.parents[1] / "target/release/esp32sim"
ROM = Path(os.environ["ESP32SIM_ROM_DIR"]) / "esp32s3_rev0_rom.elf"
CAP = HERE / "captures"

LCD_W = 172
LCD_H = 320
SCALE = 3 # esp32sim writes w <= 200 displays at 3x scale

C_BLACK = 0x0000
C_RED = 0xF800
C_GREEN = 0x07E0
C_BLUE = 0x001F
C_CYAN = 0x07FF
C_MAGENTA = 0xF81F
C_YELLOW = 0xFFE0
C_WHITE = 0xFFFF
C_ORANGE = 0xFC00
BARS = [C_RED, C_GREEN, C_BLUE, C_CYAN, C_MAGENTA, C_YELLOW, C_WHITE]


def rgb565_to_rgb8(px):
    return (((px >> 11) * 255 // 31), (((px >> 5) & 63) * 255 // 63), ((px & 31) * 255 // 31))


def swap_rb(px):
    return (px & 0x07E0) | ((px & 0xF800) >> 11) | ((px & 0x001F) << 11)


def scale_565(px, light):
    s = lambda v: (v * light + 32767) // 65535
    return (s(px >> 11) << 11) | (s((px >> 5) & 63) << 5) | s(px & 31)


def read_png_rgb(path):
    data = path.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    pos = 8
    idat = bytearray()
    w = h = 0
    while pos < len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        ctype = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            w, h, bit_depth, color_type, *_ = struct.unpack(">IIBBBBB", chunk)
            assert (bit_depth, color_type) == (8, 2)
        elif ctype == b"IDAT":
            idat.extend(chunk)
        elif ctype == b"IEND":
            break
    raw = zlib.decompress(bytes(idat))
    stride = w * 3 + 1
    out = []
    for y in range(h):
        assert raw[y * stride] == 0
        row = raw[y * stride + 1:(y + 1) * stride]
        out.append([(row[x * 3], row[x * 3 + 1], row[x * 3 + 2]) for x in range(w)])
    return w, h, out


def downsample(img):
    h = len(img) // SCALE
    w = len(img[0]) // SCALE
    assert (w, h) == (LCD_W, LCD_H), f"unexpected size {(w, h)}"
    return [[img[y * SCALE][x * SCALE] for x in range(w)] for y in range(h)]


def pattern_pixel(lx, ly, lw, lh):
    if lx < 10 and ly < 6:
        return C_RED
    if lx >= lw - 6 and ly < 10:
        return C_GREEN
    if lx < 14 and ly >= lh - 4:
        return C_BLUE
    if lx >= lw - 4 and ly >= lh - 14:
        return C_YELLOW
    if 18 <= lx < 30 and 14 <= ly < 22:
        return C_ORANGE
    if lh // 4 <= ly < (lh * 3) // 4:
        return BARS[(lx * 7) // lw]
    return C_BLACK


def expected_rotated(rot):
    frame = [[C_BLACK] * LCD_W for _ in range(LCD_H)]
    if rot == 0:
        lw, lh, fn = 172, 320, lambda x, y: (x, y)
    elif rot == 90:
        lw, lh, fn = 320, 172, lambda x, y: (y, 319 - x)
    elif rot == 180:
        lw, lh, fn = 172, 320, lambda x, y: (171 - x, 319 - y)
    elif rot == 270:
        lw, lh, fn = 320, 172, lambda x, y: (171 - y, x)
    for ly in range(lh):
        for lx in range(lw):
            gx, gy = fn(lx, ly)
            frame[gy][gx] = pattern_pixel(lx, ly, lw, lh)
    return frame


def compare_frame(stage, got_rgb, exp_565):
    mismatches = 0
    first = None
    for y in range(LCD_H):
        for x in range(LCD_W):
            want = rgb565_to_rgb8(exp_565[y][x])
            got = got_rgb[y][x]
            if got != want:
                mismatches += 1
                if first is None:
                    first = (x, y, got, want)
    if mismatches:
        raise SystemExit(f"FAIL {stage}: {mismatches} mismatched pixels; first at {first}")
    print(f"PASS {stage}: {LCD_W * LCD_H}/{LCD_W * LCD_H} pixels match")


def run_stage(stage, save_gram=False):
    png = CAP / f"{stage}.png"
    cmd = [
        BIN, "--board", "waveshare-esp32-s3-lcd-1.47", "--boot", "rom",
        "--rom", ROM, "--no-dump", "--console", "uart0",
        "--bootloader", FW / "bootloader.bin", "--ptable", FW / "partitions.bin",
        "--app", FW / "firmware.bin", "--max-seconds", "10",
        "--exit-on", f"M2 STAGE:{stage}",
        "--tft-png", png, "--pwm", "48",
    ]
    if save_gram:
        cmd += ["--gram-png", CAP / f"{stage}-gram.png"]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    res.check_returncode()
    if f"M2 STAGE:{stage}" not in res.stdout:
        raise SystemExit(f"Stage {stage} marker not seen:\n{res.stdout}\n{res.stderr}")
    if "Guru Meditation" in res.stdout:
        raise SystemExit(f"Panic in stage {stage}:\n{res.stdout}")
    pwm_line = [l for l in res.stderr.splitlines() if l.startswith("[pwm] GPIO48:")]
    w, h, rgb = read_png_rgb(png)
    assert (w, h) == (LCD_W * SCALE, LCD_H * SCALE), f"{stage}: got PNG {w}x{h}"
    return downsample(rgb), pwm_line[-1] if pwm_line else ""


def main():
    CAP.mkdir(exist_ok=True)
    base_0 = expected_rotated(0)
    base_90 = expected_rotated(90)
    base_180 = expected_rotated(180)
    base_270 = expected_rotated(270)

    rgb_order = [[swap_rb(p) for p in row] for row in base_0]
    with_patch = [row[:] for row in base_0]
    for y in range(30, 42):
        for x in range(80, 92):
            with_patch[y][x] = C_MAGENTA
    invoff = [[(~p) & 0xFFFF for p in row] for row in with_patch]
    blank = [[C_BLACK] * LCD_W for _ in range(LCD_H)]
    pwm_50 = [[scale_565(p, 32768) for p in row] for row in with_patch]
    pwm_25 = [[scale_565(p, 16384) for p in row] for row in with_patch]

    spi2_exp = [[C_BLACK] * LCD_W for _ in range(LCD_H)]
    for y in range(10, 30):
        for x in range(10, 50):
            spi2_exp[y][x] = C_CYAN
    for y in range(280, 304):
        for x in range(120, 152):
            spi2_exp[y][x] = C_MAGENTA

    soft_exp = [row[:] for row in spi2_exp]
    for y in range(120, 168):
        for x in range(60, 108):
            soft_exp[y][x] = C_GREEN
    for y in range(130, 158):
        for x in range(70, 98):
            soft_exp[y][x] = C_RED

    stages = [
        ("spi3_rot0", base_0, True),
        ("spi3_rot90", base_90, False),
        ("spi3_rot180", base_180, False),
        ("spi3_rot270", base_270, False),
        ("spi3_rgb_order", rgb_order, False),
        ("spi3_ramctrl_le", base_0, False),
        ("spi3_partial_window", with_patch, False),
        ("spi3_invoff", invoff, False),
        ("spi3_sleep", blank, False),
        ("spi3_dispoff", blank, False),
        ("spi3_reset_retain", with_patch, False),
        ("pwm_50", pwm_50, False),
        ("pwm_25", pwm_25, False),
        ("pwm_0", blank, False),
        ("spi2_pattern", spi2_exp, False),
        ("soft_spi_pattern", soft_exp, False),
    ]

    for stage, exp, save_gram in stages:
        got, pwm = run_stage(stage, save_gram=save_gram)
        compare_frame(stage, got, exp)
        if stage in ("spi3_rot0", "pwm_50", "pwm_25", "pwm_0"):
            print(f"      {pwm}")
    print(f"All {len(stages)} M2 display verification stages PASSED")


if __name__ == "__main__":
    main()
