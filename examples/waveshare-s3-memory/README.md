# Waveshare ESP32-S3-LCD-1.47 memory diagnostic

Independent MIT-licensed example for the native esp32sim CLI. The upstream MIT license and attribution in [LICENSE](../../LICENSE) apply. This unofficial profile targets [Waveshare SKU 28317](https://docs.waveshare.com/ESP32-S3-LCD-1.47), ESP32-S3R8. PCB revision is unconfirmed. The B and touch variants are outside this profile.

The board key `waveshare-esp32-s3-lcd-1.47` selects 16 MiB flash and 8 MiB octal PSRAM. The native S3 setup handles independent `--flash-mb` and `--psram-mb` overrides. The board factory alone does not resize a machine. The CPU, ROM, JEDEC flash, MR2 PSRAM density, memory map, peripherals and reset are upstream implementations. Board identity describes the intended module and does not program package-specific eFuses.

Wiring follows the [schematic and ESP-IDF example](https://docs.waveshare.com/ESP32-S3-LCD-1.47/Resources-And-Documents). See [pin constants](../../esp32s3/src/board/waveshare_lcd147.rs).

| Group | GPIO assignments |
|---|---|
| LCD | MOSI 45, SCLK 40, CS 42, D/C 41, panel reset 39, backlight 48 |
| RGB data | 38 |
| SD | CMD 15, CLK 14, D0–D3 in order 16, 18, 17, 21 |
| Buttons | BOOT 0, RESET wired to EN |

These are wiring records only. There is no panel, LED, card attachment, button interaction, browser or network integration in this milestone.

## Reproduce on Linux x86-64

Use the M1 working tree based on cbbc7a7b77b9a30ff261e078c9afec2eabfc322f. Run from the repository root with Rust 1.100.1, Python 3 and PlatformIO Core on PATH. PlatformIO uses the generic DevKitC target for compilation. Its banner describes the generic board. The project selects a 16 MB image and partition table, DIO flash and OPI PSRAM with Arduino-ESP32 2.0.17.

```sh
export ESP32SIM_ROM_DIR="$PWD/../roms"
tools/fetch-rom-elfs.sh "$ESP32SIM_ROM_DIR"
cargo build --locked --release --workspace
pio run -d examples/waveshare-s3-memory
python3 examples/waveshare-s3-memory/verify.py
```

The verifier runs the release CLI with the S3 rev0 mask ROM, bootloader, partition table and app. The first run uses profile defaults with no memory flags. Require two SPI flash boots, one software reset, matching ordered UART0 records on both boots and a final reboot pass. The second run deliberately overrides PSRAM to 4 MiB and must report a capacity failure. A zero emulator exit code alone cannot establish firmware success.

* Physical capacity and image-visible size must both be 16,777,216 bytes. The last four bytes of a fresh simulated flash must read as erased. The driver must reject a four-byte read starting at the flash limit. This checks the driver boundary without writing the flash.
* The firmware requires 8,388,608 bytes of detected PSRAM. It allocates 7 MiB from the external heap and writes distinct data at both ends of each of 112 consecutive 64 KiB spans before checking all 224 locations. This covers allocation edges and aliasing across spans. It is a sample of an allocation, not an exhaustive physical memory test.
* An exploratory 2 MiB override caused a StoreProhibited panic during heap startup on this profile and on bare S3 with 16 MiB flash. Upstream opi_psram_density cannot encode 2 MiB and leaves the initial 8 MiB MR2 density. A CLI backing-size assertion alone does not prove guest compatibility. Use 4 MiB for the negative control.

Keep the generated .pio directory, ROMs, test fixtures, logs and snapshots out of distribution. Only source and build instructions are needed. No hardware upload is required.

## Regression and exceptions

Run upstream's normal CI selection with local sockets enabled. The unfiltered run also attempts private and developer-only inputs. The commands below assume the same Linux LLVM 14 installation as qualification.

```sh
tools/fetch-micropython.sh
tools/fetch-p4-firmware.sh
export LLVM_OBJDUMP=/usr/bin/llvm-objdump-14
export MICROPYTHON_SPIRAM_IMAGE="$PWD/../micropython-spiram.bin"
curl -fsSL https://micropython.org/resources/firmware/ESP32_GENERIC-SPIRAM-20260824-v1.29.0.bin -o "$MICROPYTHON_SPIRAM_IMAGE"
echo "a8dc95b75cbbda9e5702a37166f94d08469f5b9046262be7187b1911ac07a358  $MICROPYTHON_SPIRAM_IMAGE" | sha256sum -c - || exit 1
cargo test --locked --release --workspace --no-fail-fast -- --include-ignored --skip external_
cargo test --locked --release --workspace --no-fail-fast -- --include-ignored
```

M0B attempted 2,697 tests including 2,658 passes and 39 failures. Retain both exception groups. Do not refresh goldens or suppress failures.

1. The UDP oversize test saw only one of two oversized datagrams. A separate host-only loopback probe also lost the 9,000-byte packet. Recheck on a host that delivers all three datagrams.
2. The 38 external test failures require additional build artifacts, including S3 SDMMC and TinyUSB firmware, other Arduino and IDF projects, private images and objdump listings. Unit tests do not qualify those firmware paths.

M1 unfiltered release result on Linux x86-64 with Rust 1.100.1 was 2,659 passed and 39 failed (exit 101), zero ignored or filtered. The only additional test was the passing CLI memory and override test. The same failures remain open. The separate firmware verifier passed both boots and the 4 MiB negative control. No physical board was tested.
