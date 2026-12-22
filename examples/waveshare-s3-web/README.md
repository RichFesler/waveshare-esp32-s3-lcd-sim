# Waveshare ESP32-S3-LCD-1.47 interactive browser view (M4)

Independent MIT-licensed firmware used to verify the interactive browser UI (`web/waveshare-s3-lcd147.{html,css,js}`) over the native `esp32sim --web` loopback server. Preserves upstream MIT licensing and attribution in [LICENSE](../../LICENSE).

## What it drives

- **ST7789** (`172×320`, SPI3+DMA, `X=34, Y=0`, `MADCTL=0x48`, `INVON`): asymmetric corner markers, RGBCMYW bars, and live status bars reflecting BOOT state
- **Backlight** (`GPIO 48`, 5 kHz 12-bit active-high LEDC PWM): `100%` idle, `50%` while BOOT is held
- **WS2812B-0807** (`GPIO 38`, RMT): cyan `[0,220,255]` idle, magenta `[255,0,200]` while BOOT held, green `[0,255,80]` after release
- **BOOT** (`GPIO 0`, active low) & **RESET** (`EN`): press/release updates LED, PWM, display, and UART0 log; holding BOOT while clicking Reset enters ROM `boot:0x3 (DOWNLOAD(USB/UART0))`

## Reproduce

```sh
export ESP32SIM_ROM_DIR="$PWD/../roms"
cargo build --locked --release --workspace
pio run -d examples/waveshare-s3-web
node tools/check-waveshare-ui.mjs
```

To use interactively in a browser:

```sh
target/release/esp32sim --board waveshare-esp32-s3-lcd-1.47 --boot rom \
  --rom "$ESP32SIM_ROM_DIR/esp32s3_rev0_rom.elf" --no-dump --console uart0 \
  --web 8080 --max-seconds 300 \
  --bootloader examples/waveshare-s3-web/.pio/build/web/bootloader.bin \
  --ptable examples/waveshare-s3-web/.pio/build/web/partitions.bin \
  --app examples/waveshare-s3-web/.pio/build/web/firmware.bin
```

The upstream workbench remains available at `http://127.0.0.1:8080/run.html`. Binding stays local-only (`127.0.0.1`).

## Qualification exceptions and out of scope

- Retained exceptions: 38 missing `external_*` fixture tests and intermittent host-loopback `nat::tests::udp_datagrams_over_the_mtu_are_dropped_both_ways`.
- Out of scope in M4: networking enhancements, persistent storage, MicroSD/SDMMC, Bluetooth.
