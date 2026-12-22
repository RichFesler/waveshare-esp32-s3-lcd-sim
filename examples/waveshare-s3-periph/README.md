# Waveshare ESP32-S3-LCD-1.47 peripheral diagnostic (M3)

Independent MIT-licensed diagnostic firmware and verifier for the WS2812B-0807 RGB LED, active-low BOOT button, and RESET/strap behavior on `waveshare-esp32-s3-lcd-1.47` (SKU 28317). Preserves upstream MIT licensing and attribution in [LICENSE](../../LICENSE).

## Wiring (matches `esp32s3/src/board/waveshare_lcd147.rs`)

| Function | Assignment |
|---|---|
| RGB LED (`WS2812B-0807`) | GPIO 38, single-wire, 24-bit GRB MSB-first via RMT |
| BOOT button | GPIO 0, active-low (internal pull-up) |
| RESET | `EN` (chip reset; `LCD_RST` on GPIO 39 resets only the ST7789) |

## What is verified

- **RMT-driven WS2812B (`neopixelWrite` at 10 MHz RMT)**: primaries (R, G, B), mixed colors (C, M, Y, W), brightness levels (dim red, mixed, min non-zero), off, repeated update counting, and retention across software reset (`ESP.restart()`).
- **Decoder & latch timing (unit/bus tests in `esp32s3/tests/waveshare_lcd147.rs`)**: GRB order, wrong-pin filtering (pins other than GPIO 38 ignored), incomplete frames, extra LED truncation, `LCD_RST` isolation, 240 MHz `Ws2812Chain` `< 50 µs` vs `≥ 50 µs` latch boundary, and live S3 RMT peripheral routing.
- **BOOT and RESET**:
  - Default release strap (`GPIO0=1, GPIO46=0` → `boot:0xb (SPI_FAST_FLASH_BOOT)`)
  - Runtime press/release observed immediately on GPIO 0 without altering latched straps
  - Software reset (`RTC_SW_CPU_RST`) preserves latched straps, WS2812 color, and ST7789 GRAM while releasing MCU-driven outputs
  - Hardware `EN` reset (`RST_POWERON`) latches BOOT at the reset edge (`boot:0x3 (DOWNLOAD(USB/UART0))` when held, `boot:0xb` when released)
  - ROM download mode responds to UART0 SLIP `SYNC` and stays in download mode after releasing BOOT
  - Complete power cycle (new machine/board) clears WS2812, ST7789 GRAM, backlight, and BOOT state
  - Existing S3 boards (no `boot_button()`) retain default `0x0f` straps untouched

## Hardware assumptions and limitations

- PCB revision of SKU 28317 remains unknown; physical confirmation is still required for WS2812B color order/brightness linearity, actual `GPIO46` strap level at reset, USB-Serial/JTAG download mode, hardware reset RC/debounce timing, and panel `GPIO39` (`LCD_RST`) state during ROM download mode (observed driven low by the S3 mask ROM).
- WS2812 decoding uses upstream `Ws2812Chain` policy thresholds (`150..1100 ns` high pulse, `550 ns` split, `50 µs` reset low) via RMT frames (`uses_gpio_waveform()` remains `false` for simulation throughput).
- `verify.py` tests UART0 ROM `SYNC` only (not full flash programming or USB download transport).
- Out of scope in M3: MicroSD/SDMMC, Bluetooth, browser UI, networking, persistent storage.

## Qualification exceptions

Retained from M0B/M1/M2:

- The 38 missing external firmware/objdump fixture tests (`external_*`).
- `esp-soc` `nat::tests::udp_datagrams_over_the_mtu_are_dropped_both_ways` as an **intermittent host-loopback qualification exception** (not a resolved defect).

## Reproduce

```sh
export ESP32SIM_ROM_DIR="$PWD/../roms"
cargo build --locked --release --workspace
cargo test --locked -p esp32s3 --test waveshare_lcd147
pio run -d examples/waveshare-s3-periph
python3 examples/waveshare-s3-periph/verify.py
```

Generated `.pio/` output is ignored by `.gitignore`.
