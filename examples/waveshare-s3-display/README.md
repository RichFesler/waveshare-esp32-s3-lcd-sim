# Waveshare ESP32-S3-LCD-1.47 display diagnostic (M2)

Independent MIT-licensed diagnostic firmware and pixel-level verifier for the ST7789 172×320 IPS display on the `waveshare-esp32-s3-lcd-1.47` board profile (SKU 28317).

## Wiring (matches `esp32s3/src/board/waveshare_lcd147.rs`)

| Signal | GPIO |
|---|---|
| MOSI | 45 |
| SCLK | 40 |
| CS | 42 |
| D/C | 41 |
| RESET | 39 |
| Backlight (active-high PWM/GPIO) | 48 |

## What is verified

- Hardware **SPI3_HOST with DMA** (`SPI_DMA_CH_AUTO`), hardware **SPI2_HOST with DMA**, and **software bit-banged SPI**
- Native `172×320` glass crop with portrait offset `X=34, Y=0` inside the `240×320` ST7789 GRAM
- All four vendor ESP-IDF rotations (`MADCTL` `0x48`, `0xE8`, `0x88`, `0x28`) with asymmetric corner markers and RGB565 color bars
- `MADCTL.BGR` vs RGB color order, `RAMCTRL` (`0xB0: 0x00, 0xE8`) little-endian pixel order, partial address window writes
- `INVOFF`/`INVON`, `SLPIN`/`SLPOUT`, `DISPOFF`/`DISPON`, and hardware reset (`GPIO 39`) GRAM retention
- Active-high 5 kHz 12-bit LEDC PWM backlight scaling at 100%, 50%, 25%, and 0%

## LEDC clock source and PWM resolution

- The vendor ESP-IDF demo configures LEDC low-speed mode at 5 kHz, 13-bit resolution (`LEDC_AUTO_CLK`).
- The vendor Arduino demo configures 1 kHz, 10-bit resolution via the Arduino-ESP32 3.x `ledcAttach` API.
- This diagnostic builds with Arduino-ESP32 2.0.17 (ESP-IDF 4.4), where `ledcSetup(0, 5000, 13)` selects the 40 MHz XTAL clock and rejects `div_param=250` (`40_000_000 * 256 / (5000 * 8192) = 250 < 256`). On the 80 MHz APB clock, 5 kHz × 13-bit has `div_param=500` and is valid. The diagnostic therefore uses 5 kHz, 12-bit (`4096` steps, `div_param=500` on 40 MHz XTAL) for exact 0/25/50/100% duty ratios.
- The simulator's `Ledc` model tracks the configured timer divider, duty resolution, and source clock generically and does not restrict firmware to 12-bit resolution.

## Manufacturer example adaptations and physical validation limits

The vendor `Arduino/examples/LCD_Image/Display_ST7789.cpp` (outside Git, from `Demo.zip`) was exercised with two build/harness adaptations only:

- Shimmed Arduino-ESP32 3.x `ledcAttach(pin, freq, res)` and `ledcWrite(pin, duty)` to Arduino-ESP32 2.0.17 channel-based `ledcSetup`/`ledcAttachPin`/`ledcWrite(0, duty)`.
- Passed 10-row strips to `LCD_addWindow` so the vendor function's stack VLA `uint8_t Read_D[numBytes]` stays inside Arduino's 8 KiB `loopTask` stack (40 rows overflows `loopTask`).

Because the vendor Arduino driver leaves `MADCTL = 0x00` (neither `MX` nor `BGR` set), it renders both X-mirrored and R/B-swapped under the C6-derived physical glass geometry, whereas the vendor ESP-IDF driver sets `MADCTL = 0x48` (`MX | BGR`) and renders unmirrored true RGB565 colors.

Physical validation against an actual Waveshare SKU 28317 unit remains required to confirm:

- Exact PCB revision and panel glass color order (`BGR` bit behavior) and `INVON` polarity
- Axis orientation / offset behavior across all four rotations (including vendor Arduino `MADCTL = 0x00` / `0x70`)
- Active-high LEDC backlight linearity and minimum visible duty (especially 5 kHz 13-bit under IDF 5.x vs 1 kHz 10-bit under Arduino 3.x)
- Reset timing and GRAM retention behavior on real hardware

## Regression exceptions

M2 unfiltered release workspace verification (`2,667` passed, `38` failed, `0` ignored, `0` filtered; `0` new failures vs M1's `2,659`/`39`):

- The 38 missing external firmware/objdump fixture tests (`external_*`) remain open coverage gaps.
- `esp-soc` `nat::tests::udp_datagrams_over_the_mtu_are_dropped_both_ways` failed in M0B/M1 and passed in the M2 run with no NAT code changes. Retain it as an **intermittent host-loopback qualification exception**, not a resolved defect.

## Reproduce

```sh
export ESP32SIM_ROM_DIR="$PWD/../roms"
cargo build --locked --release --workspace
pio run -d examples/waveshare-s3-display
python3 examples/waveshare-s3-display/verify.py
```

Generated `.pio/` and `captures/` directories are ignored by `.gitignore`.
