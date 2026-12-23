#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""End-to-end M6.1 OTA update and rollback qualification for Waveshare ESP32-S3-LCD-1.47.

Adapted from the LilyGO M6.2 OTA harness (`examples/dongle-ota/verify.py`).
Builds all firmware images inside a private temporary directory with ephemeral OpenSSL
certificates so no keys, certs, or snapshots ever enter Git.
"""
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import os
import re
import shutil
import socket
import ssl
import struct
import subprocess
import tempfile
import threading
import time
import zlib

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
BIN = ROOT / "target/release/esp32sim"
ROM = Path(os.environ.get("ESP32SIM_ROM_DIR", ROOT.parent / "roms")) / "esp32s3_rev0_rom.elf"
FLASH_MB = 16
MAGIC = b"WS3F0001"
HEADER_LEN = 12


def _is_usable_host_ipv4(ip: str) -> bool:
    return bool(re.fullmatch(r"\d+\.\d+\.\d+\.\d+", ip)) and not ip.startswith(("127.", "169.254.", "0."))


def detect_host_ip() -> str:
    """Pick a routable non-loopback host IPv4 address (online or offline LAN).

    lwIP keeps 127.0.0.0/8 guest-local and esp32sim's NAT does not alias 10.0.2.2 to
    host loopback, so the guest pulls OTA images from a non-loopback host interface.
    """
    env_ip = os.environ.get("M61_HOST_IP", os.environ.get("M5_HOST_IP", "")).strip()
    if env_ip:
        if not _is_usable_host_ipv4(env_ip):
            raise RuntimeError(f"override IP {env_ip!r} is not a usable non-loopback IPv4 address")
        return env_ip
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("1.1.1.1", 80))
            ip = s.getsockname()[0]
            if _is_usable_host_ipv4(ip):
                return ip
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if _is_usable_host_ipv4(ip):
                return ip
    except OSError:
        pass
    for cmd, pat in (
        (["ip", "-4", "-o", "addr", "show", "scope", "global"], r"\binet (\d+\.\d+\.\d+\.\d+)/"),
        (["ifconfig"], r"\binet (?:addr:)?(\d+\.\d+\.\d+\.\d+)\b"),
    ):
        try:
            out = subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            continue
        for match in re.finditer(pat, out):
            ip = match.group(1)
            if _is_usable_host_ipv4(ip):
                return ip
    raise RuntimeError("no non-loopback IPv4 host interface found; set M61_HOST_IP=<addr>")


def prepare(work: Path, host_ip: str, port: int):
    """Copy sources into `work`, generate ephemeral TLS certs, and build all 5 revisions."""
    shutil.copytree(HERE / "src", work / "src")
    shutil.copy(HERE / "platformio.ini", work / "platformio.ini")

    def openssl(*args):
        subprocess.run(["openssl", *args], cwd=work, check=True, capture_output=True)

    # Trusted CA and unrelated CA (for negative untrusted-CA TLS test).
    for ca_name, cn in (("ca", "Waveshare OTA Test CA"), ("badca", "Untrusted CA")):
        openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                "-keyout", f"{ca_name}.key", "-out", f"{ca_name}.pem",
                "-subj", f"/CN={cn}", "-addext", "basicConstraints=critical,CA:TRUE")

    # Leaf certs: valid (matching host_ip), wrong hostname (trusted CA), and untrusted CA.
    for name, host, signer in (
        ("server", host_ip, "ca"),
        ("wrong", "wrong-host.invalid", "ca"),
        ("untrusted", host_ip, "badca"),
    ):
        openssl("req", "-newkey", "rsa:2048", "-nodes",
                "-keyout", f"{name}.key", "-out", f"{name}.csr", "-subj", f"/CN={host}")
        # Include DNS:{host} alongside IP:{host} for mbedTLS 2.28 SAN matching.
        san = f"IP:{host},DNS:{host}" if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", host) else f"DNS:{host}"
        (work / "ext").write_text(f"subjectAltName={san}\nextendedKeyUsage=serverAuth\n")
        openssl("x509", "-req", "-in", f"{name}.csr",
                "-CA", f"{signer}.pem", "-CAkey", f"{signer}.key", "-CAcreateserial",
                "-out", f"{name}.pem", "-days", "2", "-extfile", "ext")

    ca_pem = (work / "ca.pem").read_text()
    epoch = int(time.time()) + 60
    (work / "src/fixture.h").write_text(
        f'#define ENDPOINT "{host_ip}:{port}"\n'
        f"#define FIXTURE_EPOCH {epoch}ULL\n"
        f'static const char ROOT_CA[] = R"ca({ca_pem})ca";\n'
    )
    subprocess.run(["pio", "run", "-d", str(work), "-s"], check=True)


class OtaHandler(BaseHTTPRequestHandler):
    """Serves only the current in-memory test image; suppresses request log noise."""

    def log_message(self, format, *args):
        pass

    def do_GET(self):
        if self.path != "/update.bin":
            self.send_error(404)
            return
        self.server.requests += 1
        data = self.server.data
        if self.server.truncate:
            # Complete HTTP 200 carrying only 32 KiB so image validation catches truncation.
            payload = data[:32768]
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            try:
                self.wfile.write(payload)
            except (ConnectionError, ssl.SSLError):
                pass
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data[:32768] if self.server.cut else data)
        except (ConnectionError, ssl.SSLError):
            pass


def boot(
    work: Path,
    host_ip: str,
    port: int,
    device: str,
    markers: list[str],
    image: str | None = None,
    tls: str | None = None,
    cut: bool = False,
    truncate: bool = False,
    corrupt: bool = False,
    seed: str | None = None,
) -> str:
    fw = work / ".pio/build"
    print(f"Boot {device} (image={image}, tls={tls}, cut={cut}, trunc={truncate}, corrupt={corrupt})", flush=True)
    script = work / "stop.txt"
    script.write_text("".join(f"0 waituart0 50 {m}\n" for m in markers) + "0.02 stop\n")
    cmd = [
        str(BIN),
        "--board", "waveshare-esp32-s3-lcd-1.47",
        "--boot", "rom",
        "--rom", str(ROM),
        "--console", "uart0",
        "--flash-store", str(work / "devices"),
        "--instance", device,
        "--wifi", "ssid=OtaLab,psk=otalab-pass",
        "--net", "nat",
        "--script", str(script),
        "--max-seconds", "55",
        "--no-dump",
    ]
    if seed:
        cmd += [
            "--bootloader", str(fw / seed / "bootloader.bin"),
            "--ptable", str(fw / seed / "partitions.bin"),
            "--app", str(fw / seed / "firmware.bin"),
        ]
    with HTTPServer((host_ip, port), OtaHandler) as server:
        server.requests = 0
        server.data = bytearray((fw / image / "firmware.bin").read_bytes()) if image else bytearray()
        if corrupt:
            server.data[8192] ^= 0x01
        server.cut = cut
        server.truncate = truncate
        if tls:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(str(work / f"{tls}.pem"), str(work / f"{tls}.key"))
            server.socket = ctx.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = subprocess.run(cmd, capture_output=True, timeout=180)
        finally:
            server.shutdown()
            thread.join()
        text = result.stdout.decode(errors="replace")
        err = result.stderr.decode(errors="replace")
        for line in text.splitlines():
            if line.startswith(("BOOT", "READY", "SELECT", "SELFTEST", "RESET", "HTTPS", "UPDATE", "CONFIG")):
                print("  " + line, flush=True)
        if result.returncode or any(m not in text for m in markers) or "timeout after" in err:
            raise AssertionError(f"failed {device}:\n{text[-1500:]}\n--- stderr ---\n{err[-1500:]}")
        expect_req = int(bool(image) and tls not in ("wrong", "untrusted"))
        assert server.requests == expect_req, f"{device}: expected {expect_req} HTTP requests, got {server.requests}"
    return text


def read_flash(work: Path, name: str) -> bytes:
    path = work / "devices" / name / "flash.wsf"
    assert path.stat().st_mode & 0o077 == 0, "snapshot must be private (0600)"
    raw = path.read_bytes()
    assert raw[:8] == MAGIC and len(raw) == (FLASH_MB << 20) + HEADER_LEN
    assert (zlib.crc32(raw[HEADER_LEN:]) & 0xFFFFFFFF) == int.from_bytes(raw[8:12], "little")
    return raw[HEADER_LEN:]


def parse_layout(table: bytes) -> int:
    parts = {}
    end = 0x9000
    for offset in range(0, len(table), 32):
        magic, kind, sub, start, length, raw, _ = struct.unpack_from("<HBBII16sI", table, offset)
        if magic == 0xEBEB or magic == 0xFFFF:
            break
        label = raw.rstrip(b"\0").decode()
        assert magic == 0x50AA and start >= end and length > 0 and label not in parts
        assert start % (65536 if kind == 0 else 4096) == 0 and length % 4096 == 0
        end = start + length
        assert end <= (FLASH_MB << 20)
        parts[label] = (kind, sub, start, length)
    assert parts["nvs"] == (1, 2, 0x9000, 0x5000)
    assert parts["otadata"] == (1, 0, 0xE000, 0x2000)
    assert parts["app0"] == (0, 16, 0x10000, 0x640000)
    assert parts["app1"] == (0, 17, 0x650000, 0x640000)
    return parts["app1"][2]


def ota_states(data: bytes) -> list[tuple[int, int]]:
    """Return sorted (ota_seq, img_state) tuples from both otadata sectors."""
    return sorted(
        (int.from_bytes(data[p:p + 4], "little"), int.from_bytes(data[p + 24:p + 28], "little"))
        for p in (0xE000, 0xF000)
        if data[p:p + 4] != b"\xff" * 4
    )


def verify(work: Path, host_ip: str, port: int):
    fw = work / ".pio/build"
    devices = work / "devices"

    def assert_installed(flash: bytes, offset: int, image: str):
        expected = (fw / image / "firmware.bin").read_bytes()
        assert flash[offset:offset + len(expected)] == expected, f"{image} bytes mismatch at {offset:#x}"

    table = (fw / "source/partitions.bin").read_bytes()
    app1_off = parse_layout(table)

    # 1. Stage A -> B over HTTP (app0 REV=1 -> app1 REV=2), confirm B, restart process.
    text = boot(work, host_ip, port, "source", ["READY rev=2 config=ok"], image="bridge", seed="source")
    assert "BOOT rev=1 slot=app0" in text and "SELECT app1" in text
    assert "BOOT rev=2 slot=app1 state=1" in text
    base = read_flash(work, "source")
    assert base[0x8000:0x8000 + len(table)] == table
    assert_installed(base, 0x10000, "source")
    assert_installed(base, app1_off, "bridge")
    assert ota_states(base) == [(1, 2), (2, 2)]
    restarted = boot(work, host_ip, port, "source", ["READY rev=2 config=ok"])
    assert "BOOT rev=2 slot=app1 state=2" in restarted
    base = read_flash(work, "source")
    print("PASS http_a_to_b_confirm_and_restart", flush=True)

    # 2. Fork independent instances from confirmed app1 (REV=2) for HTTPS & fault cases.
    cases = [
        ("confirmed", "good", "server", "valid"),
        ("rejected", "reject", "server", "invalid"),
        ("unconfirmed", "unconfirmed", "server", "aborted"),
        ("interrupted", "good", "server", "cut"),
        ("truncated", "good", "server", "trunc"),
        ("corrupted", "good", "server", "corrupt"),
        ("badhost", "good", "wrong", "wrong"),
        ("badca", "good", "untrusted", "untrusted"),
    ]
    for name, image, tls_cert, mode in cases:
        shutil.copytree(devices / "source", devices / name)
        expect_rev = 3 if mode == "valid" else 2
        ready = f"READY rev={expect_rev} config=ok"
        signals = {
            "valid": [ready],
            "invalid": ["SELFTEST FAILED", ready],
            "aborted": ["RESET WITHOUT CONFIRM", ready],
        }
        text = boot(
            work, host_ip, port, name,
            signals.get(mode, ["UPDATE REJECTED"]),
            image=image, tls=tls_cert,
            cut=(mode == "cut"), truncate=(mode == "trunc"), corrupt=(mode == "corrupt"),
        )
        data = read_flash(work, name)
        assert data[:0x9000] == base[:0x9000], f"{name}: bootloader/ptable changed"
        assert data[app1_off:] == base[app1_off:], f"{name}: app1/tail changed"

        if mode in signals:
            assert "HTTPS result=ESP_OK" in text and "SELECT app0" in text
            trial = {"valid": 3, "invalid": 4, "aborted": 5}[mode]
            expected_state = {"valid": 2, "invalid": 3, "aborted": 4}[mode]
            assert f"BOOT rev={trial} slot=app0 state=1" in text
            assert_installed(data, 0x10000, image)
            assert ota_states(data) == [(2, 2), (3, expected_state)]
            if mode != "valid":
                assert text.count("BOOT rev=2 slot=app1 state=2") == 2
        else:
            assert "SELECT " not in text
            assert data[0xE000:0x10000] == base[0xE000:0x10000], f"{name}: otadata altered on rejected update"
            if mode in ("wrong", "untrusted"):
                assert "mbedtls_ssl_handshake returned -0x2700" in text
                assert data[0x10000:] == base[0x10000:]
            elif mode == "corrupt":
                assert "ESP_ERR_OTA_VALIDATE_FAILED" in text

        restarted = boot(work, host_ip, port, name, [ready])
        active_slot = "app0" if expect_rev == 3 else "app1"
        assert f"BOOT rev={expect_rev} slot={active_slot} state=2" in restarted
        assert ota_states(read_flash(work, name)) == ota_states(data)
        print(f"PASS https_{name}", flush=True)

    # 3. Verify independent instance isolation: source stayed at app1 (REV=2) untouched.
    assert ota_states(read_flash(work, "source")) == [(1, 2), (2, 2)]
    assert ota_states(read_flash(work, "confirmed")) == [(2, 2), (3, 2)]
    print("PASS independent_instance_isolation", flush=True)
    print("ALL M6.1 OTA AND ROLLBACK CHECKS PASSED", flush=True)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run with Python assertions enabled (no -O)")
    host_ip = detect_host_ip()
    print(f"Using local host interface {host_ip} for ephemeral OTA server", flush=True)
    with tempfile.TemporaryDirectory(prefix="ws-s3-ota-") as td:
        with socket.socket() as s:
            s.bind((host_ip, 0))
            port = s.getsockname()[1]
        work = Path(td)
        prepare(work, host_ip, port)
        verify(work, host_ip, port)
