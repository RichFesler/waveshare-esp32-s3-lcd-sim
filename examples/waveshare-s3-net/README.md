# Waveshare ESP32-S3-LCD-1.47 networking qualification (M5)

Independent MIT-licensed firmware and test harnesses validating upstream `esp32sim` ESP32-S3 networking against the `waveshare-esp32-s3-lcd-1.47` board profile (16 MiB flash, 8 MiB octal PSRAM, ROM boot). Preserves upstream MIT licensing and attribution in [LICENSE](../../LICENSE).

## Simulated networking vs. physical RF

All tests execute real ESP32-S3 Arduino/ESP-IDF Wi-Fi, lwIP, and mbedTLS firmware inside `esp32sim`, but **the 802.11 air is simulated**:
- Frames are carried in plaintext framed as CCMP inside the emulator; pcap captures are not realistic WPA2 RF captures.
- One virtual station per AP, no roaming, no Wi-Fi power save, no 802.11n rates, no WPA3/SAE or PMF.
- Multicast and mDNS (`*.local`) do not cross the NAT.
- ICMP echo is answered inside the emulator and never leaves the host (not a reachability test).
- UDP datagrams over 1472 bytes (1500-byte IPv4 MTU minus 20-byte IP and 8-byte UDP headers) are dropped in both directions without fragmentation and counted in `[emu] nat:` (`datagrams over the MTU dropped`).
- UDP replies must match the outgoing destination IP/port; the 64-flow UDP table evicts LRU entries under pressure.

Physical hardware testing is still required to validate antenna/RF performance, real AP interoperability, regulatory compliance, and WPA2/WPA3 air-interface security.

## Certificates, credentials, and host discovery

No TLS certificates, private keys, or real network credentials are committed:
- `verify.py` generates ephemeral OpenSSL CA, valid leaf (`SAN=IP:<ip>,DNS:<ip>` for mbedTLS 2.28), hostname-mismatch leaf (`SAN=DNS:wrong-host.invalid`, signed by the trusted CA), and unrelated CA certificates in a temporary directory and sends only the public CA PEMs over UART0 at runtime.
- `verify_live.py` extracts the issuer CA from the host trust store (`/etc/ssl/certs/ca-certificates.crt`) at runtime.
- Because ESP32-S3 lwIP treats `127.0.0.0/8` as guest-local loopback and `esp32sim`'s NAT does not alias `10.0.2.2` to host loopback, `verify.py` binds guest→host test fixtures to a non-loopback host IPv4 address discovered via `M5_HOST_IP`, a UDP route probe, hostname resolution, or `ip`/`ifconfig` enumeration (Linux/macOS, online or offline LAN). `--hostfwd` and `--web` remain bound strictly to `127.0.0.1`.

## Reproduce

```sh
export ESP32SIM_ROM_DIR="$PWD/../roms"
cargo build --locked --release --workspace
pio run -d examples/waveshare-s3-net -e sta -e ap -e apsta -e live
python3 examples/waveshare-s3-net/verify.py        # deterministic local suite
python3 examples/waveshare-s3-net/verify_live.py   # separate live Internet suite
```

## UDP MTU behavior and regression exception

Guest fragmentation and NAT oversize rejection are distinct paths:
- **Guest → host `1473`-byte UDP:** ESP32-S3 lwIP fragments the packet into two IPv4 fragments before emitting 802.11 frames; `VirtualNet::ipv4()` (`esp-soc/src/net.rs:102`) drops both fragments with `[net] ignoring malformed or fragmented IPv4 packet` before `Nat::udp_out()` is reached.
- **Host → guest `1473`-byte UDP (unfragmented):** `Nat::poll()` (`esp-soc/src/nat.rs:699`) receives the unfragmented datagram from the host socket, drops it, increments `udp_oversize`, and logs `[nat] UDP hostfwd over 1472 bytes -> guest port 3333 dropped`.

### Retained exception: `nat::tests::udp_datagrams_over_the_mtu_are_dropped_both_ways`

This test failed in `m0b-all.log` and `m1-all.log` with `left: (1, 1), right: (1, 2)` at `esp-soc/src/nat/tests.rs:930`, and passed in M2–M5 with no NAT code changes.

- **Suspected cause (not yet conclusively resolved):** test-synchronization timing race over loopback. The test sends three UDP datagrams back-to-back (`1473`, `9000`, `1472`) and calls `poll_ready(&mut nat, 0)` (`esp-soc/src/nat/tests.rs:53-61`), which returns on the first `nat.poll()` yielding `!frames.is_empty()`. If the valid `1472`-byte packet and only one oversize packet have arrived before that poll drains `read_udp_forwards`, `udp_oversize` is `1` instead of `2`.
- **Status:** retained as an intermittent host-loopback qualification exception until conclusively reproduced and fixed under a dedicated stress check. No upstream networking code or test was changed in M5.

## Out of scope

- Persistent flash and NVS
- Bluetooth
- MicroSD/SDMMC
- Changes to the working upstream networking engine
