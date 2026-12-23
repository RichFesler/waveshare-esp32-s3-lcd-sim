# Waveshare ESP32-S3-LCD-1.47 OTA update and rollback (M6.1)

Independent MIT-licensed diagnostic exercising real ESP32-S3 bootloader OTA selection, application confirmation, rollback, NVS preservation, and HTTP/HTTPS pulls using persistent `WS3F0001` flash snapshots. Adapted from the LilyGO T-Dongle-S3 M6.2 methodology (`examples/dongle-ota`). Preserves upstream MIT licensing and attribution in [LICENSE](../../LICENSE).

## Layout (`default_16MB.csv`, 16 MiB flash, `dio_opi` PSRAM)

| Partition | Offset | Size |
| --- | --- | --- |
| `nvs` | `0x9000` | `0x5000` |
| `otadata` | `0xe000` | `0x2000` (two 4 KiB redundant records) |
| `app0` (`ota_0`) | `0x10000` | `0x640000` |
| `app1` (`ota_1`) | `0x650000` | `0x640000` |

## What `verify.py` verifies

All keys, certificates, firmware builds, and snapshots live in a temporary directory outside Git and are deleted on exit:
- **HTTP A→B (`source` REV 1 → `bridge` REV 2):** Arduino `HTTPClient` + `Update`, `app1` selection, `PENDING_VERIFY` boot, NVS sentinel check (`ota-m61/config`), `esp_ota_mark_app_valid_cancel_rollback()`, and persistence across process restart (`otadata`: `[(1, 2), (2, 2)]`).
- **HTTPS update & confirm (`confirmed`):** native ESP-IDF `esp_https_ota()` with trusted ephemeral CA and matching SAN (`REV 3` on `app0`), confirmed and retained across restart (`[(2, 2), (3, 2)]`).
- **Explicit self-test rollback (`rejected`):** `REV 4` calls `esp_ota_mark_app_invalid_rollback_and_reboot()`, bootloader returns to `app1` (`[(2, 2), (3, 3)]`).
- **Unconfirmed reboot rollback (`unconfirmed`):** `REV 5` calls `ESP.restart()` while `PENDING_VERIFY`, bootloader marks `ABORTED` and returns to `app1` (`[(2, 2), (3, 4)]`).
- **Interrupted & truncated downloads (`interrupted`, `truncated`):** mid-stream cut at 32 KiB and complete HTTP 200 carrying only 32 KiB leave `otadata` untouched and `app1` bootable after restart.
- **Corrupted image (`corrupted`):** flipped payload byte at offset `8192` fails `ESP_ERR_OTA_VALIDATE_FAILED`, leaving `otadata` untouched and `app1` bootable.
- **TLS hostname mismatch & untrusted CA (`badhost`, `badca`):** mbedTLS rejects handshake (`-0x2700`) before any HTTP request (`requests == 0`), leaving `app1` untouched.
- **Instance isolation:** original `source` instance remains at `app1` (`REV 2`) while forked instances transition independently.

## Reproduce

```sh
export ESP32SIM_ROM_DIR="$PWD/../roms"
cargo build --locked --release --workspace
python3 examples/waveshare-s3-ota/verify.py
```

## Known limitations

- Simulated Wi-Fi MAC/NAT only (no physical RF, real AP interoperability, or WPA3/PMF).
- Covers HTTP/HTTPS pull OTA only — not ArduinoOTA push/discovery, signed images, secure boot, eFuse anti-rollback, physical power cuts, or flash wear.
- Uses `FIXTURE_EPOCH` in the ephemeral `fixture.h` to seed the guest clock for deterministic local X.509 validity checks without external NTP.
- Do not flash `REV 1` to physical hardware; it intentionally accepts plain HTTP on an isolated test AP.
- Snapshots persist on graceful exit or handled `SIGINT`/`SIGTERM`; `SIGKILL` discards unsaved in-memory writes since the last snapshot.
