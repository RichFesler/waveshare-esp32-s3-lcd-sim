# Release Notes — Waveshare ESP32-S3-LCD-1.47 Simulator (RC1 / M7)

- **Baseline commit:** `78a12423` (built on upstream `esp32sim` `cbbc7a7b77b9a30ff261e078c9afec2eabfc322f`)
- **Proposed repository:** `RichFesler/waveshare-esp32-s3-lcd-sim`
- **Verified host platform:** Linux x86-64 (`6.8.0-149-generic`), `rustc 1.100.1`, Python `3.10.12`, OpenSSL `3.0.2`, Node `22.13.1`, PlatformIO `espressif32@6.9.0` (Arduino-ESP32 `2.0.17`), headless Google Chrome. **macOS and Windows are untested in RC1.**

## Milestone Summary

| Milestone | Commit | Highlights |
| --- | --- | --- |
| **M1** | `b3bee625` | `waveshare-esp32-s3-lcd-1.47` board profile: ESP32-S3 ROM boot, 16 MiB flash, 8 MiB octal PSRAM, boundary & reboot diagnostics. |
| **M2** | `9ab2d1ce` | ST7789 172×320 display (`X=34, Y=0`), all 4 rotations, RGB/BGR, `RAMCTRL` LE, inversion/sleep/reset, SPI3+DMA / SPI2+DMA / bit-bang SPI, active-high LEDC PWM backlight on `GPIO 48`. |
| **M3** | `d3c55ba6` | WS2812B-0807 RGB LED (`GPIO 38`, RMT GRB), active-low `BOOT` (`GPIO 0`), `RESET` (`EN`), strap sampling (`0x0b` / `0x03`), LEDC clock-source doc reconciliation. |
| **M4** | `8b472d5f` | Interactive local-only browser UI (original SVG, dynamic framebuffer, LED/PWM telemetry, PNG capture, collapsible serial console, WS reconnect, desktop & mobile layouts, cold `power_cycle()`), per-client BOOT disconnect release, MIT SPDX headers. |
| **M4.1** | `9a6fb39a` | Pointer-based `RESET` supporting secondary touch pointers for two-finger mobile `BOOT + RST`, duplicate-click suppression, cancellation, keyboard accessibility, and multi-holder explicit `BOOT` release gating. |
| **M5** | `bcc9c598` | Networking qualification (`examples/waveshare-s3-net/`): STA, standalone AP, AP+STA, virtual station & captive portal, DHCP, DNS, NTP, TCP/UDP, HTTP/HTTPS (valid CA, untrusted CA, hostname mismatch), `--hostfwd`, reconnect/reset/power-cycle, portable host-IP discovery, separate live Internet check. |
| **M6** | `d4339cfe` | Per-instance persistent flash/NVS store (`cli/src/storage.rs`, `WS3F0001` + CRC-32, `0700`/`0600`, `flash.lock`, atomic rename, `SIGINT`/`SIGTERM` save), offline `--factory-reset` (partition-table + RFC 1321 MD5 validation, NVS-only erase), offline `--erase-flash`, symlink/hardlink & `--web-dir` overlap checks, and web snapshot exposure guards. |
| **M6.1** | `78a12423` | OTA update & rollback qualification (`examples/waveshare-s3-ota/`): HTTP `HTTPClient`+`Update`, native `esp_https_ota()`, confirmation, explicit self-test rejection rollback, unconfirmed reboot rollback, interrupted/truncated/corrupted image rejection, TLS CA/hostname rejection, NVS preservation, and instance isolation. |

## Test & Regression Summary

All M1–M6.1 diagnostic suites pass in full, and the complete workspace regression suite (`-- --include-ignored` with `ESP32SIM_ROM_DIR`, `LLVM_OBJDUMP`, and `MICROPYTHON_SPIRAM_IMAGE`) shows **zero new failures** and **zero removed passes** relative to the M0B baseline:

| Log | Passed | Failed | Ignored | Filtered | Exit | Notes |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| `m0b-all.log` | 2,658 | 39 | 0 | 0 | 101 | 38 `external_*` + UDP MTU |
| `m1-all.log` | 2,659 | 39 | 0 | 0 | 101 | 38 `external_*` + UDP MTU |
| `m2-all.log` | 2,667 | 38 | 0 | 0 | 101 | 38 `external_*` (UDP passed) |
| `m3-all.log` | 2,670 | 38 | 0 | 0 | 101 | 38 `external_*` (UDP passed) |
| `m41-all.log` | 2,672 | 38 | 0 | 0 | 101 | 38 `external_*` (UDP passed) |
| `m5-all.log` | 2,672 | 38 | 0 | 0 | 101 | 38 `external_*` (UDP passed) |
| `m6-final-all.log` | 2,681 | 38 | 0 | 0 | 101 | 38 `external_*` (UDP passed) |
| `m61-all.log` | 2,681 | 38 | 0 | 0 | 101 | 38 `external_*` (UDP passed) |
| **`m7-all.log`** | **2,681** | **38** | **0** | **0** | **101** | **38 `external_*` (UDP passed)** |

### Retained Qualification Exceptions

1. **38 unavailable external fixture tests** (expected exit `101` — require external firmware images or objdump fixtures not distributed in this repository; `external_decoder_matches_objdump` runs in two suites):
   - `adc`: `external_arduino_c3`, `external_arduino_c6`, `external_arduino_s3`
   - `ble`: `external_ble_arduino_examples`, `external_full_ble_server_connects_and_times_out`, `external_full_ble_server_reads_gatt_from_script`, `external_full_ble_server_reconnects_without_uuid_corruption`, `external_full_ble_server_responds_to_active_scan`
   - `ble_flash_patch`: `external_c6_gatt_server_boots_an_image_written_over_its_ble_trampoline`
   - `board`: `external_waveshare_02_rgb_blinks_led1`
   - `classic_i2c_routes`: `external_arduino_classic_i2c_routes`
   - `classic_psram_arduino2`: `external_arduino2_no_device_is_rejected`, `external_arduino2_psram_startup_and_readback`
   - `classic_psram_arduino3`: `external_arduino3_no_device_is_rejected`, `external_arduino3_psram_startup_and_readback`
   - `classic_psram_lowhigh`: `external_arduino2_lowhigh_memory_test_reaches_heap_add`, `external_arduino2_no_device_is_rejected`
   - `cooja`: `external_nullnet_c6`
   - `goldens`: `external_awtrix_tc001`, `external_energy_scan_c6`, `external_s3_sdmmc`, `external_s3_usb_cdc`, `external_s3_usb_msc_sd`, `external_wroom32_esp_at`
   - `gpio_i2c_hooks`: `external_arduino_s3_gpio_and_i2c_detach`
   - `int_ena_probe`: `external_int_ena_probe_under_run_until_cycle`
   - `net`: `external_two_motes_exchange_nullnet_broadcasts`
   - `objdump_diff` (2 suites): `external_decoder_matches_objdump` (×2), `external_p4_decoder_matches_objdump`
   - `pin_transport`: `external_c3_arduino_pin_transport`, `external_c6_arduino_pin_transport`, `external_s3_arduino_pin_transport`
   - `ugv_rover`: `external_ugv_base_drives_and_reports_odometry`, `external_ugv_base_points_the_gimbal`
   - `wifi_phy`: `external_robot_face_matching_ap_connects`, `external_robot_face_mismatched_ap_waits`, `external_robot_face_no_ap_leaves_phy_poll`
2. **Intermittent host-loopback test:** `esp-soc` `nat::tests::udp_datagrams_over_the_mtu_are_dropped_both_ways` failed in M0B and M1 (`left: (1, 1), right: (1, 2)` at `esp-soc/src/nat/tests.rs:930`) and passed in M2–M6.1/M7. **Suspected cause (not yet conclusively resolved):** loopback timing race in `poll_ready()` returning on the first non-empty `nat.poll()`. Retained as a qualification exception.

## Known Limitations

- **Simulated RF only:** 802.11 frames are plaintext wrapped as CCMP internally; single station per AP; no roaming, power save, 802.11n rates, WPA3/SAE, PMF, multicast, or mDNS (`*.local`).
- **Guest→host loopback:** lwIP keeps `127.0.0.0/8` local and `esp32sim` NAT does not alias `10.0.2.2` to host loopback; local guest→host test fixtures bind to a non-loopback host IPv4 interface (`M5_HOST_IP` / `M61_HOST_IP` override available).
- **UDP MTU:** Guest→host `1473`-byte UDP triggers lwIP IPv4 fragmentation dropped by `VirtualNet::ipv4()`; unfragmented host→guest `1473`-byte UDP is dropped by `Nat::poll()`.
- **Persistent flash:** Guest flash writes stay in memory during execution and flush on exit or handled `SIGINT`/`SIGTERM`; `SIGKILL` or host power loss loses unsaved writes since the last snapshot. CRC-32 detects accidental corruption only, not deliberate modification. Raw `--flash-file` images manually copied inside `--web-dir` have no magic header for `static_file()` to detect.
- **OTA:** Covers HTTP/HTTPS pull only — not ArduinoOTA push/discovery, signed images, secure boot, eFuse anti-rollback, physical power cuts, or flash wear.
- **Deferred peripherals:** MicroSD/SDMMC, Bluetooth/BLE, and board-specific USB CDC/MSC behavior.
- **Platform coverage:** Linux x86-64 only; macOS and Windows are untested.
- **Pre-existing Cargo warning:** `unused dependency esp32sim-wasm-jit` in `wasm/Cargo.toml:27`.
- **Commit metadata note:** M1–M3 commits (`b3bee625`, `9ab2d1ce`, `d3c55ba6`) carry author email `rich@vwr.dev`; M4–M6.1 carry `rfesler@gmail.com`.
- **SPDX header note:** Five earlier M1–M3 files (`esp32s3/src/board/waveshare_lcd147.rs`, `esp32s3/tests/waveshare_lcd147.rs`, and the three M1–M3 `verify.py` scripts) do not yet include a top-line `SPDX-License-Identifier: MIT` comment (all are covered by the root MIT `LICENSE`).
