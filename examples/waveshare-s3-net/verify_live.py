#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Separate live Internet M5 networking test for Waveshare ESP32-S3-LCD-1.47.

Kept distinct from verify.py so offline CI runs stay deterministic. Injects a public
root CA certificate from the host trust store over UART0 at runtime (zero certs in Git).
"""
import json
import os
import pathlib
import socket
import subprocess
import threading
import time

from verify import WsClient

ROOT = pathlib.Path(__file__).resolve().parents[2]
BIN = ROOT / "target/release/esp32sim"
ROM = pathlib.Path(os.environ.get("ESP32SIM_ROM_DIR", ROOT.parent / "roms")) / "esp32s3_rev0_rom.elf"
LIVE_FW = pathlib.Path(__file__).resolve().parent / ".pio/build/live"
LIVE_HOST = os.environ.get("M5_LIVE_HOST", "example.com")
CA_BUNDLE = pathlib.Path(os.environ.get("M5_CA_BUNDLE", "/etc/ssl/certs/ca-certificates.crt"))


def free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def extract_issuer_ca_pem(host: str) -> str:
    """Extract the root/issuer cert matching host's TLS chain from the system bundle."""
    out = subprocess.check_output(
        ["openssl", "s_client", "-showcerts", "-connect", f"{host}:443", "-servername", host],
        input=b"", stderr=subprocess.DEVNULL, timeout=15,
    ).decode(errors="replace")
    certs = []
    cur = []
    in_cert = False
    for line in out.splitlines():
        if "BEGIN CERTIFICATE" in line:
            in_cert = True
            cur = [line]
        elif "END CERTIFICATE" in line and in_cert:
            cur.append(line)
            certs.append("\n".join(cur) + "\n")
            in_cert = False
        elif in_cert:
            cur.append(line)
    # Prefer the matching root from the system trust store by issuer CN if available.
    if certs and CA_BUNDLE.is_file():
        last = certs[-1]
        issuer = subprocess.check_output(
            ["openssl", "x509", "-noout", "-issuer", "-nameopt", "RFC2253"],
            input=last.encode(),
        ).decode().strip().removeprefix("issuer=")
        cn = next((p[3:] for p in issuer.split(",") if p.startswith("CN=")), None)
        if cn:
            bundle_pem = CA_BUNDLE.read_text(errors="replace")
            block = []
            inside = False
            for line in bundle_pem.splitlines():
                if "BEGIN CERTIFICATE" in line:
                    inside = True
                    block = [line]
                elif "END CERTIFICATE" in line and inside:
                    block.append(line)
                    inside = False
                    cand = "\n".join(block) + "\n"
                    subj = subprocess.check_output(
                        ["openssl", "x509", "-noout", "-subject", "-nameopt", "RFC2253"],
                        input=cand.encode(),
                    ).decode().strip()
                    if f"CN={cn}" in subj:
                        return cand
                elif inside:
                    block.append(line)
    if not certs:
        raise RuntimeError(f"could not fetch TLS chain for {host}")
    return certs[-1]


def main():
    ca_pem = extract_issuer_ca_pem(LIVE_HOST)
    web_port = free_tcp_port()
    proc = subprocess.Popen([
        str(BIN),
        "--board", "waveshare-esp32-s3-lcd-1.47",
        "--boot", "rom",
        "--rom", str(ROM),
        "--no-dump",
        "--console", "uart0",
        "--web", str(web_port),
        "--max-seconds", "90",
        "--bootloader", str(LIVE_FW / "bootloader.bin"),
        "--ptable", str(LIVE_FW / "partitions.bin"),
        "--app", str(LIVE_FW / "firmware.bin"),
        "--wifi", "ssid=m5-lab,psk=m5-lab-pass",
        "--net", "nat",
    ], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    stderr_lines: list[str] = []
    t = threading.Thread(target=lambda: [stderr_lines.append(l.rstrip("\n")) for l in proc.stderr], daemon=True)
    t.start()
    log = ""
    ws = None
    try:
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and not any("board UI:" in l for l in stderr_lines):
            time.sleep(0.05)
        ws = WsClient(web_port)

        def pump(needle: str, timeout: float = 35.0, start: int = 0):
            nonlocal log
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                if needle in log[start:]:
                    return
                try:
                    msg = ws.recv(timeout=0.5)
                except TimeoutError:
                    continue
                if isinstance(msg, bytes):
                    continue
                obj = json.loads(msg)
                if obj.get("t") == "serial" and obj.get("src") == "uart0":
                    log += obj.get("data", "")
            raise TimeoutError(f"timeout waiting for {needle!r}; tail:\n{log[start:][-1200:]}")

        pump("M5_READY", timeout=20.0)
        start = len(log)
        ws.send(json.dumps({"t": "serial", "src": "uart0", "line": "CA_BEGIN"}))
        time.sleep(0.02)
        for line in ca_pem.strip().splitlines():
            ws.send(json.dumps({"t": "serial", "src": "uart0", "line": line}))
            time.sleep(0.015)
        ws.send(json.dumps({"t": "serial", "src": "uart0", "line": "CA_END"}))
        pump("M5_PEM_LOADED slot=1", timeout=15.0, start=start)

        run_start = len(log)
        ws.send(json.dumps({"t": "serial", "src": "uart0", "line": f"CFG live={LIVE_HOST}"}))
        pump("M5_DONE PROFILE=live", timeout=60.0, start=run_start)
        seg = log[run_start:]
        for line in seg.splitlines():
            if line.startswith("M5_LIVE "):
                print(line)
        for key in ["M5_LIVE STA_ASSOC ok=1", "M5_LIVE DNS ok=1", "M5_LIVE HTTP ok=1", "M5_LIVE HTTPS_CA ok=1"]:
            assert key in seg, f"missing {key!r}\n{seg}"
        print("NOTE: NTP result above reflects whether host UDP/123 reaches pool.ntp.org.")
        print("ALL M5 LIVE INTERNET CHECKS PASSED")
    finally:
        if ws:
            ws.close()
        proc.terminate()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()
        t.join(timeout=2.0)


if __name__ == "__main__":
    main()
