#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Deterministic local M5 networking qualification for Waveshare ESP32-S3-LCD-1.47.

Spawns ephemeral loopback TCP, UDP, HTTP, and HTTPS servers plus temporary OpenSSL
CA/leaf certificates under a temp directory so no keys or certs ever touch Git.
Exercises simulated Wi-Fi MAC/NAT paths under esp32sim (not physical RF).
"""
import asyncio
import base64
import hashlib
import json
import os
import pathlib
import re
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request


class WsClient:
    """Minimal stdlib RFC 6455 client for esp32sim's local --web socket (avoids third-party deps)."""

    def __init__(self, port: int):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=10.0)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            "GET /ws HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("WebSocket handshake closed")
            head += chunk
        end = head.index(b"\r\n\r\n") + 4
        if not head.startswith(b"HTTP/1.1 101"):
            raise RuntimeError(f"WebSocket handshake failed: {head[:end]!r}")
        expected = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        )
        if expected not in head[:end]:
            raise RuntimeError("WebSocket Sec-WebSocket-Accept mismatch")
        self.buf = bytearray(head[end:])
        self.lock = threading.Lock()

    def _read_exact(self, n: int, timeout: float) -> bytes:
        deadline = time.monotonic() + timeout
        while len(self.buf) < n:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError()
            self.sock.settimeout(rem)
            chunk = self.sock.recv(65536)
            if not chunk:
                raise EOFError("WebSocket closed")
            self.buf.extend(chunk)
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def recv(self, timeout: float = 0.5) -> str | bytes:
        deadline = time.monotonic() + timeout
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError()
            h = self._read_exact(2, rem)
            op = h[0] & 0x0F
            masked = (h[1] & 0x80) != 0
            length = h[1] & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2, deadline - time.monotonic()))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8, deadline - time.monotonic()))[0]
            mask = self._read_exact(4, deadline - time.monotonic()) if masked else b""
            data = self._read_exact(length, max(0.5, deadline - time.monotonic()))
            if masked:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
            if op == 1:
                return data.decode("utf-8", errors="replace")
            if op == 2:
                return data
            if op == 8:
                raise EOFError("WebSocket close frame")
            if op == 9:
                self._send_frame(10, data)

    def _send_frame(self, op: int, payload: bytes):
        mask = os.urandom(4)
        n = len(payload)
        hdr = bytearray([0x80 | op])
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr.extend(struct.pack("!H", n))
        else:
            hdr.append(0x80 | 127)
            hdr.extend(struct.pack("!Q", n))
        hdr.extend(mask)
        masked_payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        with self.lock:
            self.sock.sendall(bytes(hdr) + masked_payload)

    def send(self, text: str):
        self._send_frame(1, text.encode("utf-8"))

    def close(self):
        try:
            self._send_frame(8, b"")
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass

ROOT = pathlib.Path(__file__).resolve().parents[2]
BIN = ROOT / "target/release/esp32sim"
ROM = pathlib.Path(os.environ.get("ESP32SIM_ROM_DIR", ROOT.parent / "roms")) / "esp32s3_rev0_rom.elf"
STA_FW = pathlib.Path(__file__).resolve().parent / ".pio/build/sta"
AP_FW = pathlib.Path(__file__).resolve().parent / ".pio/build/ap"
APSTA_FW = pathlib.Path(__file__).resolve().parent / ".pio/build/apsta"


def free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _is_usable_host_ipv4(ip: str) -> bool:
    return bool(re.fullmatch(r"\d+\.\d+\.\d+\.\d+", ip)) and not ip.startswith(("127.", "169.254.", "0."))


def detect_host_ip() -> str:
    """Pick a routable non-loopback host IPv4 address portably (online or offline).

    lwIP treats 127.0.0.0/8 as guest-local loopback, and esp32sim's NAT does not
    alias 10.0.2.2 to host loopback, so guest->host test servers must bind to a
    non-loopback host IPv4 address rather than 127.0.0.1.
    """
    env_ip = os.environ.get("M5_HOST_IP", "").strip()
    if env_ip:
        if not _is_usable_host_ipv4(env_ip):
            raise RuntimeError(f"M5_HOST_IP={env_ip!r} is not a usable non-loopback IPv4 address")
        return env_ip
    # 1. Default-route UDP connect (no packets sent; selects the primary egress IP).
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("1.1.1.1", 80))
            ip = s.getsockname()[0]
            if _is_usable_host_ipv4(ip):
                return ip
    except OSError:
        pass
    # 2. Hostname resolution fallback (works on offline LANs with /etc/hosts or mDNS).
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if _is_usable_host_ipv4(ip):
                return ip
    except OSError:
        pass
    # 3. Interface enumeration fallback: Linux `ip` or macOS/BSD `ifconfig`.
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
    raise RuntimeError("no non-loopback IPv4 host interface found; set M5_HOST_IP=<addr>")


def gen_ephemeral_certs(tmp: pathlib.Path, host_ip: str) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path, pathlib.Path, pathlib.Path, pathlib.Path]:
    """Generate a trusted CA, an unrelated CA, a valid leaf cert, and a hostname-mismatch leaf cert."""
    ca_key = tmp / "ca.key"
    ca_crt = tmp / "ca.pem"
    bad_key = tmp / "bad-ca.key"
    bad_crt = tmp / "bad-ca.pem"
    leaf_key = tmp / "leaf.key"
    leaf_csr = tmp / "leaf.csr"
    leaf_crt = tmp / "leaf.pem"
    badhost_key = tmp / "badhost.key"
    badhost_csr = tmp / "badhost.csr"
    badhost_crt = tmp / "badhost.pem"
    ext = tmp / "ext.cnf"
    badhost_ext = tmp / "badhost-ext.cnf"

    # Include DNS:{host_ip} alongside IP:{host_ip}: mbedTLS 2.28 (Arduino-ESP32 2.0.17)
    # skips CN fallback when a SAN extension exists and does not match iPAddress SANs.
    ext.write_text(
        "basicConstraints=CA:FALSE\n"
        "keyUsage=digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n"
        f"subjectAltName=IP:{host_ip},DNS:{host_ip}\n"
    )
    badhost_ext.write_text(
        "basicConstraints=CA:FALSE\n"
        "keyUsage=digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n"
        "subjectAltName=DNS:wrong-host.invalid\n"
    )
    run_ssl = lambda args: subprocess.run(["openssl", *args], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    run_ssl(["req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
             "-subj", "/CN=m5-ephemeral-ca", "-keyout", str(ca_key), "-out", str(ca_crt)])
    run_ssl(["req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
             "-subj", "/CN=m5-untrusted-ca", "-keyout", str(bad_key), "-out", str(bad_crt)])
    run_ssl(["req", "-newkey", "rsa:2048", "-nodes",
             "-subj", f"/CN={host_ip}", "-keyout", str(leaf_key), "-out", str(leaf_csr)])
    run_ssl(["x509", "-req", "-days", "2", "-in", str(leaf_csr),
             "-CA", str(ca_crt), "-CAkey", str(ca_key), "-CAcreateserial",
             "-extfile", str(ext), "-out", str(leaf_crt)])
    run_ssl(["req", "-newkey", "rsa:2048", "-nodes",
             "-subj", "/CN=wrong-host.invalid", "-keyout", str(badhost_key), "-out", str(badhost_csr)])
    run_ssl(["x509", "-req", "-days", "2", "-in", str(badhost_csr),
             "-CA", str(ca_crt), "-CAkey", str(ca_key), "-CAcreateserial",
             "-extfile", str(badhost_ext), "-out", str(badhost_crt)])
    return ca_crt, bad_crt, leaf_crt, leaf_key, badhost_crt, badhost_key


class LocalServers:
    """Host-interface TCP echo, UDP echo, HTTP, and HTTPS fixtures with clean shutdown."""

    def __init__(
        self,
        bind_ip: str,
        leaf_crt: pathlib.Path,
        leaf_key: pathlib.Path,
        badhost_crt: pathlib.Path,
        badhost_key: pathlib.Path,
    ):
        self.bind_ip = bind_ip
        self.stop = threading.Event()
        self.threads: list[threading.Thread] = []
        self.sockets: list[socket.socket] = []
        self.tcp_port = self._start_tcp_echo()
        self.udp_port = self._start_udp_echo()
        self.http_port = self._start_http(use_tls=False)
        self.https_port = self._start_http(use_tls=True, cert=leaf_crt, key=leaf_key)
        self.https_badhost_port = self._start_http(use_tls=True, cert=badhost_crt, key=badhost_key)

    def _start_tcp_echo(self) -> int:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((self.bind_ip, 0))
        srv.listen(8)
        srv.settimeout(0.2)
        self.sockets.append(srv)

        def run():
            while not self.stop.is_set():
                try:
                    conn, _ = srv.accept()
                except OSError:
                    continue
                with conn:
                    conn.settimeout(2.0)
                    try:
                        data = conn.recv(2048)
                        if data:
                            conn.sendall(b"ECHO:" + data)
                    except OSError:
                        pass

        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.threads.append(t)
        return srv.getsockname()[1]

    def _start_udp_echo(self) -> int:
        srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        srv.bind((self.bind_ip, 0))
        srv.settimeout(0.2)
        self.sockets.append(srv)

        def run():
            while not self.stop.is_set():
                try:
                    data, peer = srv.recvfrom(2048)
                except OSError:
                    continue
                if len(data) >= 1400:
                    # Preserve exact payload size for the 1472-byte UDP MTU test.
                    srv.sendto(data, peer)
                else:
                    srv.sendto(b"ECHO:" + data, peer)

        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.threads.append(t)
        return srv.getsockname()[1]

    def _start_http(self, use_tls: bool, cert: pathlib.Path | None = None, key: pathlib.Path | None = None) -> int:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((self.bind_ip, 0))
        srv.listen(8)
        srv.settimeout(0.2)
        self.sockets.append(srv)
        ctx = None
        if use_tls:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(str(cert), str(key))
        body = b"m5-https-ok\n" if use_tls else b"m5-http-ok\n"
        resp = (
            b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
            + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
            + body
        )

        def run():
            while not self.stop.is_set():
                try:
                    raw, _ = srv.accept()
                except OSError:
                    continue
                raw.settimeout(5.0)
                try:
                    conn = ctx.wrap_socket(raw, server_side=True) if ctx else raw
                    with conn:
                        conn.recv(2048)
                        conn.sendall(resp)
                except (OSError, ssl.SSLError):
                    try:
                        raw.close()
                    except OSError:
                        pass

        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.threads.append(t)
        return srv.getsockname()[1]

    def close(self):
        self.stop.set()
        for s in self.sockets:
            try:
                s.close()
            except OSError:
                pass
        for t in self.threads:
            t.join(timeout=1.0)


class EmuSession:
    """Drives esp32sim over its local --web WebSocket for deterministic UART0 & reset control."""

    def __init__(self, fw_dir: pathlib.Path, extra_args: list[str], max_seconds: int = 90, env: dict[str, str] | None = None):
        self.web_port = free_tcp_port()
        cmd = [
            str(BIN),
            "--board", "waveshare-esp32-s3-lcd-1.47",
            "--boot", "rom",
            "--rom", str(ROM),
            "--no-dump",
            "--console", "uart0",
            "--web", str(self.web_port),
            "--max-seconds", str(max_seconds),
            "--bootloader", str(fw_dir / "bootloader.bin"),
            "--ptable", str(fw_dir / "partitions.bin"),
            "--app", str(fw_dir / "firmware.bin"),
            *extra_args,
        ]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=0, env=env)
        self.stderr_lines: list[str] = []
        self._err_thread = threading.Thread(target=self._drain_err, daemon=True)
        self._err_thread.start()
        self._log_lock = threading.Lock()
        self._log = ""
        self._out_thread = threading.Thread(target=self._drain_out, daemon=True)
        self._out_thread.start()
        self.ws = None

    @property
    def log(self) -> str:
        with self._log_lock:
            return self._log

    def _drain_out(self):
        fd = self.proc.stdout.fileno()
        while True:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            with self._log_lock:
                self._log += chunk.decode("utf-8", errors="replace")

    def _drain_err(self):
        for line in self.proc.stderr:
            self.stderr_lines.append(line.rstrip("\n"))

    async def connect(self):
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if any("board UI:" in l for l in self.stderr_lines):
                break
            await asyncio.sleep(0.05)
        else:
            raise RuntimeError(f"esp32sim failed to start: {self.stderr_lines[-20:]}")
        self.ws = WsClient(self.web_port)

    async def pump_until(self, needle: str, timeout: float = 25.0, start_pos: int = 0) -> str:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            cur = self.log
            if needle in cur[start_pos:]:
                return cur
            await asyncio.sleep(0.03)
        raise TimeoutError(f"timeout waiting for {needle!r}; log tail:\n{self.log[start_pos:][-1200:]}")

    async def send_line(self, line: str):
        self.ws.send(json.dumps({"t": "serial", "src": "uart0", "line": line}))

    async def send_pem(self, tag: str, pem_text: str):
        start = len(self.log)
        await self.send_line(f"{tag}_BEGIN")
        await asyncio.sleep(0.02)
        for line in pem_text.strip().splitlines():
            await self.send_line(line)
            await asyncio.sleep(0.015)
        await self.send_line(f"{tag}_END")
        slot = "1" if tag == "CA" else "2"
        await self.pump_until(f"M5_PEM_LOADED slot={slot}", timeout=15.0, start_pos=start)

    async def close(self) -> str:
        if self.ws:
            self.ws.close()
        self.proc.terminate()
        try:
            self.proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=2.0)
        self._err_thread.join(timeout=2.0)
        self._out_thread.join(timeout=2.0)
        return "\n".join(self.stderr_lines)


def build_dns_query(name: str) -> bytes:
    header = struct.pack("!HHHHHH", 0x1234, 0x0100, 1, 0, 0, 0)
    labels = b"".join(bytes([len(p)]) + p.encode("ascii") for p in name.split(".")) + b"\x00"
    return header + labels + struct.pack("!HH", 1, 1)


def parse_dns_first_a(resp: bytes) -> str:
    ancount = struct.unpack("!H", resp[6:8])[0]
    assert ancount >= 1, f"expected DNS answer, got ancount={ancount}"
    # Question section starts at 12; skip QNAME + QTYPE/QCLASS.
    pos = 12
    while resp[pos] != 0:
        pos += 1 + resp[pos]
    pos += 5
    # Skip answer NAME (pointer or labels).
    if (resp[pos] & 0xC0) == 0xC0:
        pos += 2
    else:
        while resp[pos] != 0:
            pos += 1 + resp[pos]
        pos += 1
    rtype, _rclass, _ttl, rdlen = struct.unpack("!HHIH", resp[pos:pos + 10])
    pos += 10
    assert rtype == 1 and rdlen == 4, f"unexpected DNS record type={rtype} len={rdlen}"
    return socket.inet_ntoa(resp[pos:pos + 4])


def assert_contains(text: str, needle: str, label: str):
    if needle not in text:
        raise AssertionError(f"FAIL {label}: missing {needle!r}\n--- tail ---\n{text[-1500:]}")
    print(f"PASS {label}")


async def test_sta_nat_and_resets(servers: LocalServers, ca_crt: pathlib.Path, bad_crt: pathlib.Path):
    htcp = free_tcp_port()
    hudp = free_udp_port()
    emu = EmuSession(STA_FW, [
        "--wifi", "ssid=m5-lab,psk=m5-lab-pass",
        "--net", "nat",
        "--hostfwd", f"tcp:127.0.0.1:{htcp}-:8080",
        "--hostfwd", f"udp:127.0.0.1:{hudp}-:3333",
    ], max_seconds=120, env={**os.environ, "ESP_EMU_DEBUG_NET": "1"})
    await emu.connect()
    try:
        await emu.pump_until("M5_READY", timeout=20.0)
        assert_contains(emu.log, "boot:0xb (SPI_FAST_FLASH_BOOT)", "sta_rom_boot")

        await emu.send_pem("CA", ca_crt.read_text())
        await emu.send_pem("BADCA", bad_crt.read_text())
        cfg = (
            f"CFG host={servers.bind_ip} tcp={servers.tcp_port} udp={servers.udp_port} "
            f"http={servers.http_port} https={servers.https_port} "
            f"https_badhost={servers.https_badhost_port} epoch={int(time.time())}"
        )
        start = len(emu.log)
        await emu.send_line(cfg)
        await emu.pump_until("M5_DONE PROFILE=sta", timeout=45.0, start_pos=start)
        seg = emu.log[start:]

        assert_contains(seg, "M5_CHECK STA_ASSOC ok=1 ip=10.0.2.15", "wifi_sta_wpa2_dhcp")
        assert_contains(seg, "M5_CHECK TCP_G2H ok=1 reply=ECHO:m5-tcp-ping", "tcp_guest_to_host")
        assert_contains(seg, "M5_CHECK UDP_G2H ok=1 mtu_rx=1472 over_rx=0", "udp_guest_to_host_and_mtu")
        assert_contains(seg, "M5_CHECK HTTP_G2H ok=1 code=200 body=m5-http-ok", "http_guest_to_host")
        assert_contains(seg, "M5_CHECK HTTPS_VALID_CA ok=1 code=200 body=m5-https-ok", "https_valid_ca")
        assert_contains(seg, "M5_CHECK HTTPS_INVALID_CA_REJECTED ok=1", "https_invalid_ca_rejected")
        assert_contains(seg, "M5_CHECK HTTPS_HOSTNAME_MISMATCH_REJECTED ok=1", "https_hostname_mismatch_rejected")
        assert_contains(seg, "M5_CHECK RECONNECT ok=1 disc=1 http=1", "wifi_disconnect_reconnect")

        # Host -> guest TCP port forwarding (HTTP + raw echo).
        with urllib.request.urlopen(f"http://127.0.0.1:{htcp}/health", timeout=5) as r:
            body = r.read().decode().strip()
            assert r.status == 200 and body == "m5-guest-http-ok", f"unexpected /health: {r.status} {body}"
        with socket.create_connection(("127.0.0.1", htcp), timeout=5) as s:
            s.settimeout(5)
            s.sendall(b"host-tcp\n")
            chunks = []
            while True:
                data = s.recv(128)
                if not data:
                    break
                chunks.append(data)
                if b"\n" in data:
                    break
            echo = b"".join(chunks).decode().strip()
            assert echo == "ECHO:host-tcp", f"unexpected TCP hostfwd echo: {echo!r}"
        print("PASS hostfwd_tcp_host_to_guest")

        # Host -> guest UDP port forwarding (normal echo + unfragmented 1473 B oversize NAT drop).
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as u:
            u.settimeout(5)
            u.sendto(b"host-udp", ("127.0.0.1", hudp))
            data, _ = u.recvfrom(128)
            assert data == b"ECHO:host-udp", f"unexpected UDP hostfwd echo: {data!r}"
            u.sendto(b"X" * 1473, ("127.0.0.1", hudp))
            u.settimeout(0.4)
            try:
                extra, _ = u.recvfrom(2048)
                raise AssertionError(f"oversize 1473 B hostfwd UDP must be dropped, got {len(extra)} B")
            except socket.timeout:
                pass
        print("PASS hostfwd_udp_host_to_guest")

        # Software reset (ESP.restart()).
        sw_start = len(emu.log)
        await emu.send_line("REBOOT")
        await emu.pump_until("M5_READY", timeout=20.0, start_pos=sw_start)
        assert_contains(emu.log[sw_start:], "M5_BOOT profile=1 rst=3", "sw_reset_reason")
        cfg_min = f"CFG host={servers.bind_ip} http={servers.http_port}"
        sw_cfg = len(emu.log)
        await emu.send_line(cfg_min)
        await emu.pump_until("M5_DONE PROFILE=sta", timeout=30.0, start_pos=sw_cfg)
        assert_contains(emu.log[sw_cfg:], "M5_CHECK HTTP_G2H ok=1 code=200", "sw_reset_reconnect_http")

        # Hardware EN reset via WebSocket {"t":"reset"}.
        en_start = len(emu.log)
        emu.ws.send(json.dumps({"t": "reset"}))
        await emu.pump_until("M5_READY", timeout=20.0, start_pos=en_start)
        assert_contains(emu.log[en_start:], "boot:0xb (SPI_FAST_FLASH_BOOT)", "en_reset_rom_boot")
        en_cfg = len(emu.log)
        await emu.send_line(cfg_min)
        await emu.pump_until("M5_DONE PROFILE=sta", timeout=30.0, start_pos=en_cfg)
        assert_contains(emu.log[en_cfg:], "M5_CHECK HTTP_G2H ok=1 code=200", "en_reset_reconnect_http")

        # Full cold power cycle via WebSocket power off -> power on.
        pc_start = len(emu.log)
        emu.ws.send(json.dumps({"t": "power", "on": 0}))
        await asyncio.sleep(0.25)
        emu.ws.send(json.dumps({"t": "power", "on": 1}))
        await emu.pump_until("M5_READY", timeout=20.0, start_pos=pc_start)
        assert_contains(emu.log[pc_start:], "boot:0xb (SPI_FAST_FLASH_BOOT)", "power_cycle_rom_boot")
        pc_cfg = len(emu.log)
        await emu.send_line(cfg_min)
        await emu.pump_until("M5_DONE PROFILE=sta", timeout=30.0, start_pos=pc_cfg)
        assert_contains(emu.log[pc_cfg:], "M5_CHECK HTTP_G2H ok=1 code=200", "power_cycle_reconnect_http")
    finally:
        stderr = await emu.close()
        if sys.exc_info()[0] is not None:
            print("=== esp32sim stderr ===", file=sys.stderr)
            print(stderr[-3000:], file=sys.stderr)
    assert_contains(stderr, "[net] ignoring malformed or fragmented IPv4 packet", "guest_udp_1473_fragment_dropped_by_virtualnet")
    assert_contains(stderr, "over 1472 bytes -> guest port 3333 dropped", "nat_hostfwd_udp_1473_oversize_dropped")


async def test_offline_dns_ntp_and_refusal(servers: LocalServers):
    emu = EmuSession(STA_FW, [
        "--wifi", "ssid=m5-lab,psk=m5-lab-pass",
        "--net", "none,epoch=1767225600",
    ], max_seconds=60)
    await emu.connect()
    try:
        await emu.pump_until("M5_READY", timeout=20.0)
        start = len(emu.log)
        await emu.send_line(f"CFG offline=1 host={servers.bind_ip} tcp={servers.tcp_port}")
        await emu.pump_until("M5_DONE PROFILE=offline", timeout=30.0, start_pos=start)
        seg = emu.log[start:]
        assert_contains(seg, "M5_CHECK OFFLINE_DNS ok=1 ip=10.0.2.3", "offline_dns_responder")
        assert_contains(seg, "M5_CHECK OFFLINE_NTP ok=1 epoch=17672256", "offline_ntp_epoch")
        assert_contains(seg, "M5_CHECK OFFLINE_TCP_REFUSED ok=1", "offline_tcp_fast_refuse")
    finally:
        await emu.close()


async def test_wrong_psk_rejected():
    emu = EmuSession(STA_FW, [
        "--wifi", "ssid=m5-lab,psk=wrong-pass",
        "--net", "none",
    ], max_seconds=30)
    await emu.connect()
    try:
        await emu.pump_until("M5_READY", timeout=20.0)
        start = len(emu.log)
        await emu.send_line("CFG offline=1")
        await emu.pump_until("M5_DONE PROFILE=sta_failed", timeout=25.0, start_pos=start)
        seg = emu.log[start:]
        assert "GOT_IP" not in seg, f"wrong PSK must not get DHCP lease:\n{seg}"
        assert_contains(seg, "M5_EVT DISCONNECTED", "wrong_psk_disconnect_event")
    finally:
        await emu.close()


async def test_apsta_and_captive_portal(servers: LocalServers):
    ap_http = free_tcp_port()
    ap_dns = free_udp_port()
    emu = EmuSession(APSTA_FW, [
        "--wifi", "ssid=m5-lab,psk=m5-lab-pass",
        "--net", "nat",
        "--wifi-sta", "ssid=m5-ap,psk=m5-ap-pass",
        "--hostfwd", f"tcp:127.0.0.1:{ap_http}-:80",
        "--hostfwd", f"udp:127.0.0.1:{ap_dns}-:53",
    ], max_seconds=90)
    await emu.connect()
    try:
        await emu.pump_until("M5_READY", timeout=20.0)
        assert_contains(emu.log, "M5_AP STARTED ok=1 ssid=m5-ap ip=192.168.4.1", "softap_started")
        assert_contains(emu.log, "M5_PORTAL UP dns=53 http=80", "captive_portal_started")

        start = len(emu.log)
        await emu.send_line(f"CFG host={servers.bind_ip} http={servers.http_port}")
        await emu.pump_until("M5_DONE PROFILE=apsta", timeout=35.0, start_pos=start)
        await emu.pump_until("M5_EVT AP_STA_IP ip=192.168.4.2", timeout=20.0)
        seg = emu.log[start:]
        assert_contains(seg, "M5_CHECK APSTA_UPLINK ok=1 ip=10.0.2.15", "apsta_uplink_sta")
        assert_contains(seg, "M5_CHECK APSTA_HTTP ok=1 code=200", "apsta_uplink_http")

        # Captive-portal wildcard DNS check through virtual station (--hostfwd udp -> :53).
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as u:
            u.settimeout(5)
            u.sendto(build_dns_query("captive.apple.com"), ("127.0.0.1", ap_dns))
            resp, _ = u.recvfrom(512)
            ans = parse_dns_first_a(resp)
            assert ans == "192.168.4.1", f"expected captive DNS 192.168.4.1, got {ans}"
        print("PASS captive_portal_wildcard_dns")

        # Captive-portal HTTP 302 redirect and landing page through virtual station.
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        opener = urllib.request.build_opener(NoRedirect)
        try:
            opener.open(f"http://127.0.0.1:{ap_http}/generate_204", timeout=5)
            raise AssertionError("expected 302 redirect from /generate_204")
        except urllib.error.HTTPError as e:
            loc = e.headers.get("Location")
            assert e.code == 302 and loc == "http://192.168.4.1/portal", f"unexpected 302: {e.code} {loc}"
        with urllib.request.urlopen(f"http://127.0.0.1:{ap_http}/portal", timeout=5) as r:
            body = r.read().decode().strip()
            assert r.status == 200 and "m5-captive-portal-ok" in body, f"unexpected portal page: {r.status} {body}"
        print("PASS captive_portal_http_redirect_and_page")
    finally:
        await emu.close()


async def test_standalone_ap():
    ap_http = free_tcp_port()
    ap_dns = free_udp_port()
    # Standalone WIFI_AP: only --wifi-sta attaches; no --wifi uplink or --net flag.
    emu = EmuSession(AP_FW, [
        "--wifi-sta", "ssid=m5-ap,psk=m5-ap-pass",
        "--hostfwd", f"tcp:127.0.0.1:{ap_http}-:80",
        "--hostfwd", f"udp:127.0.0.1:{ap_dns}-:53",
    ], max_seconds=60)
    await emu.connect()
    try:
        await emu.pump_until("M5_READY", timeout=20.0)
        assert_contains(emu.log, "M5_AP STARTED ok=1 ssid=m5-ap ip=192.168.4.1", "standalone_ap_started")
        assert_contains(emu.log, "M5_PORTAL UP dns=53 http=80", "standalone_ap_portal_up")
        await emu.pump_until("M5_EVT AP_STA_IP ip=192.168.4.2", timeout=20.0)
        print("PASS standalone_ap_dhcp_lease")

        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as u:
            u.settimeout(5)
            u.sendto(build_dns_query("connectivitycheck.gstatic.com"), ("127.0.0.1", ap_dns))
            resp, _ = u.recvfrom(512)
            ans = parse_dns_first_a(resp)
            assert ans == "192.168.4.1", f"expected standalone AP DNS 192.168.4.1, got {ans}"
        print("PASS standalone_ap_dns")

        with urllib.request.urlopen(f"http://127.0.0.1:{ap_http}/portal", timeout=5) as r:
            body = r.read().decode().strip()
            assert r.status == 200 and "m5-captive-portal-ok" in body, f"unexpected standalone AP page: {r.status} {body}"
        print("PASS standalone_ap_http")
    finally:
        await emu.close()


async def main():
    host_ip = detect_host_ip()
    print(f"Using local host interface {host_ip} for guest->host servers")
    with tempfile.TemporaryDirectory(prefix="ws-s3-m5-") as td:
        tmp = pathlib.Path(td)
        ca_crt, bad_crt, leaf_crt, leaf_key, badhost_crt, badhost_key = gen_ephemeral_certs(tmp, host_ip)
        servers = LocalServers(host_ip, leaf_crt, leaf_key, badhost_crt, badhost_key)
        try:
            await test_sta_nat_and_resets(servers, ca_crt, bad_crt)
            await test_offline_dns_ntp_and_refusal(servers)
            await test_wrong_psk_rejected()
            await test_standalone_ap()
            await test_apsta_and_captive_portal(servers)
        finally:
            servers.close()
    print("ALL M5 DETERMINISTIC LOCAL NETWORKING CHECKS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
