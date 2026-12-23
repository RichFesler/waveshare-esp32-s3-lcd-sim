# Waveshare ESP32-S3-LCD-1.47 Simulator

An open-source, board-specific simulator for the **Waveshare ESP32-S3-LCD-1.47** (SKU 28317), built on [esp32sim](https://github.com/mikroverk/esp32sim) (`UPSTREAM_README.md`). It boots the real ESP32-S3 mask ROM, second-stage bootloader, and unmodified ESP-IDF / Arduino-ESP32 firmware with an interactive local browser interface, simulated Wi-Fi/NAT networking, unencrypted persistent flash snapshots with locking and CRC-32 checks, and full A/B OTA update and rollback support.

> **Upstream docs:** The original `esp32sim` README (all chips, boards, demos, and relative links) is preserved unmodified in [UPSTREAM_README.md](UPSTREAM_README.md).

<p align="center">
  <img src="docs/images/waveshare-s3-lcd147/desktop.png" alt="Desktop simulator view showing live 172x320 ST7789 display, WS2812B LED, BOOT/RST controls, telemetry, and serial console" width="680">
</p>

<p align="center">
  <img src="docs/images/waveshare-s3-lcd147/boot-held.png" alt="BOOT button held showing magenta RGB LED and 50 percent dimmed backlight" width="460">
  &nbsp;&nbsp;
  <img src="docs/images/waveshare-s3-lcd147/mobile.png" alt="Responsive mobile layout at 390x844" width="210">
</p>

## Supported Hardware

Target board: **`--board waveshare-esp32-s3-lcd-1.47`** (Waveshare ESP32-S3-LCD-1.47, SKU 28317).

- **MCU:** ESP32-S3 (dual-core Xtensa LX7, 240 MHz, mask ROM boot)
- **Memory:** 16 MiB flash (`DIO`), 8 MiB octal PSRAM (`OPI`)
- **Display:** ST7789 TFT, 172×320 native, portrait offset `X=34, Y=0`, all 4 rotations, RGB565/BGR, `RAMCTRL` little-endian, inversion/sleep/reset retention, SPI3+DMA / SPI2+DMA / bit-bang SPI (`MOSI=45`, `SCLK=40`, `CS=42`, `D/C=41`, `RST=39`)
- **Backlight:** Active-high LEDC PWM on `GPIO 48`
- **RGB LED:** WS2812B-0807 on `GPIO 38` (RMT single-wire, GRB 24-bit MSB-first)
- **Buttons:** Active-low `BOOT` on `GPIO 0` (strap sampling into `0x0b` flash / `0x03` download mode), `RESET` on `EN`
- **Networking:** Simulated 802.11 STA, standalone SoftAP, AP+STA, virtual station (`--wifi-sta`), DHCP, DNS, NTP, TCP/UDP, HTTP/HTTPS, `--hostfwd`

See the full [Hardware Support Matrix](docs/waveshare-s3-lcd147-matrix.md) for verified simulated behavior, unverified physical hardware assumptions, and unsupported peripherals.

## Verified Environment & Prerequisites

This release candidate has been built and verified on **Linux x86-64 only** (macOS and Windows are untested):

- **OS:** Linux x86-64 (`6.8.0-149-generic`)
- **Rust:** `rustc 1.100.1` (Cargo, `--locked`)
- **Python:** `3.10.12` (stdlib only for all verification scripts)
- **OpenSSL:** `3.0.2` (for ephemeral local TLS test certificates)
- **PlatformIO:** `espressif32@6.9.0` / Arduino-ESP32 `2.0.17` (for building diagnostic firmware)
- **Node.js & Chrome:** Node `22.13.1` + headless Google Chrome (for `tools/check-waveshare-ui.mjs`)

## Installation & Build

```sh
git clone https://github.com/RichFesler/waveshare-esp32-s3-lcd-sim.git
cd waveshare-esp32-s3-lcd-sim
cargo build --locked --release --workspace
```

The native executable is written to `target/release/esp32sim`.

## ROM Acquisition

Espressif mask ROM ELFs are **not** included in this repository. Download them locally into a directory outside Git (for example `../roms`) and point `ESP32SIM_ROM_DIR` at it:

```sh
tools/fetch-rom-elfs.sh ../roms
export ESP32SIM_ROM_DIR="$PWD/../roms"
```

## Building & Running Firmware

Each diagnostic example under `examples/waveshare-s3-*` is a standalone MIT-licensed PlatformIO project targeting 16 MiB flash and 8 MiB octal PSRAM:

```sh
pio run -d examples/waveshare-s3-web
target/release/esp32sim \
  --board waveshare-esp32-s3-lcd-1.47 \
  --boot rom \
  --no-dump \
  --console uart0 \
  --web 8080 \
  --max-seconds 300 \
  --bootloader examples/waveshare-s3-web/.pio/build/web/bootloader.bin \
  --ptable examples/waveshare-s3-web/.pio/build/web/partitions.bin \
  --app examples/waveshare-s3-web/.pio/build/web/firmware.bin
```

Open `http://127.0.0.1:8080/` in a browser. The upstream development workbench remains available at `http://127.0.0.1:8080/run.html`.

## Interactive Browser Interface

- Original SVG depiction of the Waveshare ESP32-S3-LCD-1.47 (SKU 28317)
- Live framebuffer sized dynamically from binary WebSocket headers (172×320, pixel-sharp aspect ratio)
- Live WS2812B-0807 RGB LED color/glow and PWM backlight brightness indicator
- Tactile `BOOT` (pointer/touch/keyboard hold & release, automatic release on `pointercancel`, `blur`, `visibilitychange`, and client disconnect with multi-holder arbitration) and `RST` (pointer-based activation supporting two-finger mobile `BOOT + RST` into ROM download mode, keyboard `Enter`/`Space` accessible, single reset per activation)
- Power off / cold power-on cycle (`power_cycle()` clears display GRAM, LED latch, backlight, and BOOT state)
- `Enlarge display` toggle, `Screenshot PNG` export, collapsible/pausable/clearable serial console with port selector, and exponential-backoff WebSocket reconnect
- Local-only server binding (`127.0.0.1`) with strict WebSocket `Origin` validation and static-file isolation

## Networking, Persistent Flash & OTA

### Networking

Attach a virtual AP and NAT relay with `--wifi`, or join the guest's own SoftAP with `--wifi-sta`:

```sh
# Station + NAT + host-to-guest forwarding (local-only bind)
target/release/esp32sim --board waveshare-esp32-s3-lcd-1.47 --boot rom \
  --wifi ssid=lab,psk=lab-pass --net nat \
  --hostfwd tcp:127.0.0.1:8080-:8080 --hostfwd udp:127.0.0.1:3333-:3333 ...

# Offline deterministic subnet (built-in DNS 10.0.2.3 + stratum-1 SNTP)
... --wifi ssid=lab,psk=lab-pass --net none,epoch=1767225600
```

> **Note:** The 802.11 air is simulated (plaintext frames wrapped as CCMP internally). Physical hardware testing is still required for RF performance, real AP interoperability, regulatory compliance, and WPA2/WPA3 air-interface security.

### Persistent Flash & NVS (`--flash-store`)

Store per-instance snapshots **outside** the Git repository and **outside** `--web-dir`:

```sh
# Persistent instance (writes 16 MiB + 12 B WS3F0001 CRC-32 snapshot on exit / SIGINT / SIGTERM)
target/release/esp32sim --board waveshare-esp32-s3-lcd-1.47 --boot rom \
  --flash-store "$HOME/.local/share/waveshare-s3-sim" --instance dev1 \
  --bootloader ... --ptable ... --app ...

# Offline factory reset (validates partition table + MD5, erases only NVS subtype 2)
target/release/esp32sim --board waveshare-esp32-s3-lcd-1.47 \
  --flash-store "$HOME/.local/share/waveshare-s3-sim" --instance dev1 --factory-reset

# Offline complete flash erase (fills entire 16 MiB payload with 0xff)
target/release/esp32sim --board waveshare-esp32-s3-lcd-1.47 \
  --flash-store "$HOME/.local/share/waveshare-s3-sim" --instance dev1 --erase-flash
```

Existing volatile mode (no storage flags) and raw `--flash-file` remain available. Named stores enforce `0700` instance directories, `0600` single-link snapshots/locks, OS `try_lock()` exclusion, symlink/hardlink refusal, and `--web-dir` overlap checks. See [examples/waveshare-s3-flash/README.md](examples/waveshare-s3-flash/README.md) for crash-recovery guarantees and `SIGKILL` limitations.

### OTA Updates & Rollback

Verified end-to-end with real ESP32-S3 bootloader selection, `HTTPClient` + `Update`, native `esp_https_ota()`, NVS preservation, confirmation, explicit self-test rejection rollback, unconfirmed reboot rollback, interrupted/truncated/corrupted image rejection, and TLS CA/hostname rejection. See [examples/waveshare-s3-ota/README.md](examples/waveshare-s3-ota/README.md).

## Running the Qualification Suites

```sh
export ESP32SIM_ROM_DIR="$PWD/../roms"
python3 examples/waveshare-s3-memory/verify.py
python3 examples/waveshare-s3-display/verify.py
python3 examples/waveshare-s3-periph/verify.py
node tools/check-waveshare-ui.mjs
python3 examples/waveshare-s3-net/verify.py       # deterministic local suite
python3 examples/waveshare-s3-net/verify_live.py  # separate live Internet suite
python3 examples/waveshare-s3-flash/verify.py
python3 examples/waveshare-s3-ota/verify.py
```

See [Release Notes & Known Limitations](docs/waveshare-s3-lcd147-release-notes.md) for exact regression results and retained exceptions.

## Supported & Unsupported Capabilities

- **Supported (simulated):** ESP32-S3 ROM boot, 16 MiB flash, 8 MiB octal PSRAM, ST7789 172×320 TFT + PWM backlight, WS2812B-0807 RGB LED, BOOT/RESET/power-cycle, interactive browser UI, Wi-Fi STA/AP/AP+STA/captive portal/DHCP/DNS/NTP/TCP/UDP/HTTP/HTTPS/`--hostfwd`, persistent locked flash/NVS snapshots, factory reset/erase, HTTP/HTTPS OTA and rollback.
- **Unsupported / deferred:** MicroSD/SDMMC, Bluetooth/BLE, physical RF/WPA3/PMF, multicast/mDNS (`*.local`), ArduinoOTA push/discovery, signed images/secure boot/eFuse anti-rollback, continuous write-through flash persistence (`SIGKILL` drops unsaved writes since last snapshot), macOS/Windows validation.

## Attribution & License

- Built on **esp32sim** (baseline commit `cbbc7a7b77b9a30ff261e078c9afec2eabfc322f`), MIT License — Copyright (c) 2026 Joakim Eriksson, Alice, and Mattia Fiumara. See [LICENSE](LICENSE) and [UPSTREAM_README.md](UPSTREAM_README.md).
- Persistent flash storage (`cli/src/storage.rs`), snapshot web guards, and OTA diagnostic methodology were adapted from the MIT-licensed **LilyGO T-Dongle-S3** simulator reference (commit `443489c`).
- All Waveshare-specific artwork (SVG dongle), code, and diagnostics are original MIT-licensed contributions. No manufacturer visual assets or proprietary firmware are included.
