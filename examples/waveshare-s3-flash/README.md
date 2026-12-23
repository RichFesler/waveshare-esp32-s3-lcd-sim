# Waveshare ESP32-S3-LCD-1.47 persistent flash and NVS (M6)

Independent MIT-licensed firmware and end-to-end verification suite for `--flash-store` / `--instance` / `--factory-reset` / `--erase-flash` on `waveshare-esp32-s3-lcd-1.47` (16 MiB flash, 8 MiB octal PSRAM). Preserves upstream MIT licensing and attribution in [LICENSE](../../LICENSE).

## Snapshot format & crash recovery

Snapshots live outside the repository at `<store>/<instance>/flash.wsf`:
- Bytes `0..8`: `WS3F0001` (distinct from LilyGO's `LGS3F001` magic so cross-board snapshots cannot be silently loaded).
- Bytes `8..12`: IEEE CRC-32 (little-endian) over the flash payload. Detects accidental corruption or truncation, not deliberate tampering.
- Bytes `12..`: exact raw flash image (`16,777,216` bytes for Waveshare S3-LCD-1.47).

## Crash recovery guarantees and limitations

- **Guaranteed (atomic replace):** writes go to `flash.wsf.tmp` (`0600`), fsync file contents, atomically rename over `flash.wsf`, and fsync the directory on Unix. A crash mid-write leaves the previous complete snapshot intact; the next lock holder ignores `flash.wsf.tmp` on load and discards it on save. `flash.lock` is a separate stable inode (`0600`, single link) locked via OS `try_lock()`, so the kernel releases it automatically on exit or `SIGKILL`.
- **Guaranteed (graceful shutdown):** handled `SIGINT`/`SIGTERM` (reusing upstream `cli`'s `interrupt` module) stops the run loop cleanly and persists the snapshot before exiting (`130`).
- **Limitation (abrupt termination):** guest flash writes stay in memory during a run and are persisted only on exit or handled `SIGINT`/`SIGTERM`. `SIGKILL` or host power loss loses writes made since the last saved snapshot. Continuous write-through persistence is out of scope.
- **Limitation (integrity):** CRC-32 detects accidental corruption or truncation, not deliberate tampering.

## Factory reset vs. complete flash erase

- **`--factory-reset` (offline only):** Validates the entire ESP partition table (`0x8000..0x8c00`) — end marker, MD5 integrity record (`0xeb 0xeb`) when present, magic `0xaa 0x50`, `>= 0x9000`, 4 KiB alignment, bounds, non-overlap, and presence of at least one NVS partition — before modifying any byte. If validation fails, the original `flash.wsf` snapshot is left byte-for-byte unchanged. On success, erases **only** data/NVS partitions (`type=1, subtype=2`) to `0xff`; bootloader, partition table, application/OTA slots, `otadata`, `phy_init`, `nvs_keys`, and filesystem/data partitions (`keep`) survive.
- **`--erase-flash` (offline only):** Sets the entire flash payload to `0xff` (retaining the valid `WS3F0001` header and CRC-32). The next run with firmware inputs re-seeds the instance from scratch.

Volatile mode (neither `--flash-store` nor `--flash-file`) and upstream `--flash-file` remain unchanged.

## Security model and browser exposure review

- Instance names are restricted to `1..=64` ASCII letters, digits, `_`, or `-`.
- Symlinked `--flash-store` roots, symlinked instance directories, symlinked/hardlinked snapshots or lock files, and group/other-accessible permissions (`dir` != `0700`, `flash.wsf` / `flash.lock` != `0600`) are refused.
- **Named snapshots:** `esp-soc/src/web.rs` (`static_file`) refuses `.wsf`, `.wsf.tmp`, `.lgs`, `.lgs.tmp`, `flash.lock`, symlink targets matching those names, and renamed files starting with `WS3F0001` or `LGS3F001`.
- **Startup isolation check:** when `--web` is active, `cli` rejects any `--flash-file` inside `--web-dir` and any `--flash-store` overlapping `--web-dir` in either direction (canonicalizing symlinks, dangling symlinks, and not-yet-created paths) before creating or opening files.
- **Legacy raw `--flash-file` risk:** raw `--flash-file` images have no magic header and use arbitrary filenames (e.g., `flash.bin`), so if a user manually places one inside `--web-dir` outside the CLI check, `static_file()` cannot detect it by name or header alone. Always store `--flash-file` images and `--flash-store` directories (which may hold Wi-Fi credentials or private NVS data) **outside** any `--web-dir` and outside the Git repository.

## Reproduce

```sh
export ESP32SIM_ROM_DIR="$PWD/../roms"
cargo build --locked --release --workspace
pio run -d examples/waveshare-s3-flash
python3 examples/waveshare-s3-flash/verify.py
```

## Out of scope

- OTA confirmation and rollback qualification (reserved for M6.1)
- MicroSD/SDMMC
- Bluetooth
