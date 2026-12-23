#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""End-to-end M6 persistent flash, NVS, locking, security, reset, and erase verification."""
import base64
import hashlib
import json
import os
import pathlib
import shutil
import signal
import socket
import stat
import struct
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[2]
BIN = ROOT / "target/release/esp32sim"
ROM = pathlib.Path(os.environ.get("ESP32SIM_ROM_DIR", ROOT.parent / "roms")) / "esp32s3_rev0_rom.elf"
FW = pathlib.Path(__file__).resolve().parent / ".pio/build/flash"
FLASH_SIZE = 16 * 1024 * 1024
MAGIC = b"WS3F0001"
HEADER_LEN = 12


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def seed_args() -> list[str]:
    return [
        "--bootloader", str(FW / "bootloader.bin"),
        "--ptable", str(FW / "partitions.bin"),
        "--app", str(FW / "firmware.bin"),
    ]


def base_args(extra: list[str]) -> list[str]:
    return [
        str(BIN),
        "--board", "waveshare-esp32-s3-lcd-1.47",
        "--boot", "rom",
        "--rom", str(ROM),
        "--no-dump",
        "--console", "uart0",
        *extra,
    ]


def run_cli(extra: list[str], timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(base_args(extra), capture_output=True, text=True, timeout=timeout)


def assert_contains(text: str, needle: str, label: str):
    if needle not in text:
        raise AssertionError(f"FAIL {label}: missing {needle!r}\n--- output ---\n{text[-1600:]}")
    print(f"PASS {label}")


class WsClient:
    """Minimal stdlib RFC 6455 client for local --web power-cycle and UART0 commands."""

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
            head += self.sock.recv(4096)
        assert head.startswith(b"HTTP/1.1 101"), f"WS upgrade failed: {head!r}"
        expected = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        )
        assert expected in head

    def send(self, text: str):
        payload = text.encode("utf-8")
        mask = os.urandom(4)
        hdr = bytearray([0x81])
        n = len(payload)
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr.extend(struct.pack("!H", n))
        else:
            hdr.append(0x80 | 127)
            hdr.extend(struct.pack("!Q", n))
        hdr.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.sock.sendall(bytes(hdr) + masked)

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def start_interactive(extra: list[str]):
    port = free_port()
    proc = subprocess.Popen(
        base_args(["--web", str(port), *extra]),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=0,
    )
    out_buf = []
    err_buf = []
    lock = threading.Lock()

    def drain_out():
        fd = proc.stdout.fileno()
        while True:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            with lock:
                out_buf.append(chunk.decode("utf-8", errors="replace"))

    def drain_err():
        for line in proc.stderr:
            with lock:
                err_buf.append(line)

    t_out = threading.Thread(target=drain_out, daemon=True)
    t_err = threading.Thread(target=drain_err, daemon=True)
    t_out.start()
    t_err.start()

    def stdout_text():
        with lock:
            return "".join(out_buf)

    def stderr_text():
        with lock:
            return "".join(err_buf)

    def wait_for(buf_fn, needle: str, start: int = 0, timeout: float = 20.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if needle in buf_fn()[start:]:
                return
            if proc.poll() is not None:
                raise RuntimeError(f"process exited early ({proc.returncode}) waiting for {needle!r}\n{stdout_text()}\n{stderr_text()}")
            time.sleep(0.03)
        raise TimeoutError(f"timeout waiting for {needle!r}\n{stdout_text()[start:]}\n{stderr_text()}")

    wait_for(stderr_text, "board UI:")
    ws = WsClient(port)
    return proc, ws, port, stdout_text, stderr_text, wait_for, (t_out, t_err)


def stop_sigterm(proc: subprocess.Popen, ws: WsClient | None, threads):
    if ws:
        ws.close()
    proc.send_signal(signal.SIGTERM)
    rc = proc.wait(timeout=15)
    for t in threads:
        t.join(timeout=2)
    return rc


def main():
    with tempfile.TemporaryDirectory(prefix="ws-s3-m6-") as td:
        store = pathlib.Path(td) / "store"
        store.mkdir(mode=0o700)

        # 1. Volatile mode preserved: two runs without --flash-store start fresh each time.
        r1 = run_cli([*seed_args(), "--max-seconds", "1"])
        r2 = run_cli([*seed_args(), "--max-seconds", "1"])
        assert r1.returncode == 0 and r2.returncode == 0
        assert_contains(r1.stdout, "M6_BOOT rst=1 flash=16777216 boot_count=1 label=default blob_ok=1 keep=INIT", "volatile_run_1")
        assert_contains(r2.stdout, "M6_BOOT rst=1 flash=16777216 boot_count=1 label=default blob_ok=1 keep=INIT", "volatile_run_2")

        # 2. First persistent run (inst-a): set NVS label, gracefully save via SIGTERM.
        proc, ws, _, out_a, err_a, wait_a, threads = start_interactive([
            "--flash-store", str(store), "--instance", "inst-a", *seed_args(), "--max-seconds", "60",
        ])
        wait_a(out_a, "M6_READY")
        assert_contains(out_a(), "M6_BOOT rst=1 flash=16777216 boot_count=1 label=default blob_ok=1 keep=INIT", "persist_first_boot")
        ws.send(json.dumps({"t": "serial", "src": "uart0", "line": "LABEL alpha-val"}))
        wait_a(out_a, "M6_LABEL_SET label=alpha-val")
        rc = stop_sigterm(proc, ws, threads)
        assert rc == 130, f"expected clean SIGTERM save exit 130, got {rc}\n{err_a()}"
        assert_contains(err_a(), "[flash] saved 16777216 bytes", "sigterm_graceful_save")

        # Verify private permissions, snapshot magic, and exact size.
        inst_a = store / "inst-a"
        snap_a = inst_a / "flash.wsf"
        lock_a = inst_a / "flash.lock"
        assert stat.S_IMODE(inst_a.stat().st_mode) == 0o700, "instance dir must be 0700"
        assert stat.S_IMODE(snap_a.stat().st_mode) == 0o600, "snapshot must be 0600"
        assert stat.S_IMODE(lock_a.stat().st_mode) == 0o600, "lock must be 0600"
        assert snap_a.stat().st_size == FLASH_SIZE + HEADER_LEN, "snapshot size must match 16 MiB + 12 B header"
        assert snap_a.read_bytes()[:8] == MAGIC, "snapshot magic must be WS3F0001"
        print("PASS snapshot_permissions_header_and_size")

        # 3. Resume inst-a WITHOUT firmware seeds + cold power cycle + clean restart.
        proc, ws, _, out_a, err_a, wait_a, threads = start_interactive([
            "--flash-store", str(store), "--instance", "inst-a", "--max-seconds", "60",
        ])
        wait_a(out_a, "M6_READY")
        assert_contains(out_a(), "M6_BOOT rst=1 flash=16777216 boot_count=2 label=alpha-val blob_ok=1 keep=PRESENT", "persist_resume_no_seeds")

        # Concurrent lock rejection while inst-a is running.
        dup = run_cli(["--flash-store", str(store), "--instance", "inst-a", "--max-seconds", "1"])
        assert dup.returncode == 2 and "already locked" in dup.stderr, f"expected lock refusal: {dup.returncode} {dup.stderr}"
        print("PASS concurrent_instance_lock_refused")

        # Power cycle inside the running session preserves NVS and keep partition.
        pos = len(out_a())
        ws.send(json.dumps({"t": "power", "on": 0}))
        time.sleep(0.25)
        ws.send(json.dumps({"t": "power", "on": 1}))
        wait_a(out_a, "M6_READY", start=pos)
        assert_contains(out_a()[pos:], "boot_count=3 label=alpha-val blob_ok=1 keep=PRESENT", "persist_across_power_cycle")
        rc = stop_sigterm(proc, ws, threads)
        assert rc == 130, f"expected exit 130, got {rc}"

        # 4. Independent instance isolation (inst-b).
        proc_b, ws_b, _, out_b, err_b, wait_b, threads_b = start_interactive([
            "--flash-store", str(store), "--instance", "inst-b", *seed_args(), "--max-seconds", "60",
        ])
        wait_b(out_b, "M6_READY")
        assert_contains(out_b(), "boot_count=1 label=default blob_ok=1 keep=INIT", "instance_b_starts_isolated")
        ws_b.send(json.dumps({"t": "serial", "src": "uart0", "line": "LABEL beta-val"}))
        wait_b(out_b, "M6_LABEL_SET label=beta-val")
        assert stop_sigterm(proc_b, ws_b, threads_b) == 130

        # Confirm inst-a still holds boot_count=4 / alpha-val while ignoring a stale .tmp file.
        stale_tmp = inst_a / "flash.wsf.tmp"
        stale_tmp.write_bytes(b"stale partial write")
        ra = run_cli(["--flash-store", str(store), "--instance", "inst-a", "--max-seconds", "1"])
        assert ra.returncode == 0
        assert_contains(ra.stdout, "boot_count=4 label=alpha-val blob_ok=1 keep=PRESENT", "stale_tmp_ignored_and_instances_isolated")
        assert not stale_tmp.exists(), "stale staging file must be removed after clean save"
        print("PASS stale_tmp_cleared_on_save")

        # 5. Snapshot corruption and foreign magic rejection.
        corrupt = store / "inst-corrupt"
        corrupt.mkdir(mode=0o700)
        bad_bytes = bytearray(snap_a.read_bytes())
        bad_bytes[HEADER_LEN + 0x100] ^= 0x01
        (corrupt / "flash.wsf").write_bytes(bad_bytes)
        os.chmod(corrupt / "flash.wsf", 0o600)
        rc = run_cli(["--flash-store", str(store), "--instance", "inst-corrupt", "--max-seconds", "1"])
        assert rc.returncode == 2 and "checksum" in rc.stderr, f"expected checksum failure: {rc.stderr}"
        print("PASS corrupt_snapshot_rejected")

        foreign = store / "inst-foreign"
        foreign.mkdir(mode=0o700)
        fbytes = bytearray(snap_a.read_bytes())
        fbytes[:8] = b"LGS3F001"
        (foreign / "flash.wsf").write_bytes(fbytes)
        os.chmod(foreign / "flash.wsf", 0o600)
        rc = run_cli(["--flash-store", str(store), "--instance", "inst-foreign", "--max-seconds", "1"])
        assert rc.returncode == 2 and "version or checksum" in rc.stderr, f"expected foreign magic failure: {rc.stderr}"
        print("PASS foreign_magic_snapshot_rejected")

        # 6. Security checks: unsafe names, symlinks, hardlinks, exposed perms, conflicting flags.
        bad_name = run_cli(["--flash-store", str(store), "--instance", "../escape", "--max-seconds", "1"])
        assert bad_name.returncode == 2
        sym_root = pathlib.Path(td) / "sym-store"
        sym_root.symlink_to(store)
        bad_root = run_cli(["--flash-store", str(sym_root), "--instance", "inst-a", "--max-seconds", "1"])
        assert bad_root.returncode == 2
        bad_mix = run_cli(["--flash-store", str(store), "--instance", "inst-a", "--flash-file", str(pathlib.Path(td) / "x.bin"), "--max-seconds", "1"])
        assert bad_mix.returncode == 2
        bad_reset_seed = run_cli(["--flash-store", str(store), "--instance", "inst-a", "--factory-reset", *seed_args()])
        assert bad_reset_seed.returncode == 2
        bad_both = run_cli(["--flash-store", str(store), "--instance", "inst-a", "--factory-reset", "--erase-flash"])
        assert bad_both.returncode == 2
        print("PASS cli_security_and_flag_rejections")

        # Browser must never expose snapshots, staging files, locks, or renamed WS3F0001 files.
        web_dir = pathlib.Path(td) / "web"
        web_dir.mkdir(mode=0o700)
        # CLI must refuse --flash-file inside --web-dir and overlapping --flash-store (incl. symlinks).
        sym_web = pathlib.Path(td) / "sym-web"
        sym_web.symlink_to(web_dir)
        for bad_args in (
            ["--web", "0", "--web-dir", str(web_dir), "--flash-file", str(web_dir / "new" / "flash.bin")],
            ["--web", "0", "--web-dir", str(sym_web), "--flash-file", str(web_dir / "raw.bin")],
            ["--web", "0", "--web-dir", str(web_dir), "--flash-store", str(web_dir / "store"), "--instance", "x"],
            ["--web", "0", "--web-dir", str(web_dir), "--flash-store", str(td), "--instance", "x"],
        ):
            r = run_cli([*bad_args, "--max-seconds", "1"])
            assert r.returncode == 2 and "must not" in r.stderr, f"expected overlap refusal for {bad_args}: {r.returncode} {r.stderr}"
        print("PASS cli_web_dir_overlap_rejections")

        (web_dir / "flash.wsf").write_bytes(b"WS3F0001secret")
        (web_dir / "flash.wsf.tmp").write_bytes(b"partial")
        (web_dir / "flash.lock").write_bytes(b"")
        (web_dir / "renamed.bin").write_bytes(b"WS3F0001secret")
        (web_dir / "public.txt").write_bytes(b"ok")
        wproc, wws, wport, _, _, _, wthreads = start_interactive(["--web-dir", str(web_dir), "--max-seconds", "30"])
        try:
            for hidden in ("flash.wsf", "flash.wsf.tmp", "flash.lock", "renamed.bin"):
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{wport}/{hidden}", timeout=5)
                    raise AssertionError(f"web server must refuse /{hidden}")
                except urllib.error.HTTPError as e:
                    assert e.code == 404, f"expected 404 for /{hidden}, got {e.code}"
            with urllib.request.urlopen(f"http://127.0.0.1:{wport}/public.txt", timeout=5) as resp:
                assert resp.status == 200 and resp.read() == b"ok"
            print("PASS browser_blocks_snapshot_exposure")
        finally:
            stop_sigterm(wproc, wws, wthreads)

        # 7. Offline --factory-reset safety: corrupt partition-table MD5 and malformed entry
        #    (with valid WS3F0001 CRC-32 header) must fail without modifying the snapshot.
        import zlib

        def write_wrapped_snapshot(path: pathlib.Path, payload: bytes):
            path.write_bytes(MAGIC + struct.pack("<I", zlib.crc32(payload) & 0xFFFFFFFF) + payload)
            os.chmod(path, 0o600)

        bad_md5_dir = store / "inst-bad-md5"
        bad_md5_dir.mkdir(mode=0o700)
        good_payload = bytearray(snap_a.read_bytes()[HEADER_LEN:])
        # Confirm ESP-IDF MD5 row is at 0x8080 for partitions.csv (4 entries).
        assert good_payload[0x8080:0x8082] == b"\xeb\xeb", "expected MD5 record at 0x8080"
        bad_md5_payload = bytearray(good_payload)
        bad_md5_payload[0x8090] ^= 0x01
        bad_md5_snap = bad_md5_dir / "flash.wsf"
        write_wrapped_snapshot(bad_md5_snap, bytes(bad_md5_payload))
        before_md5 = bad_md5_snap.read_bytes()
        r_md5 = run_cli(["--flash-store", str(store), "--instance", "inst-bad-md5", "--factory-reset"])
        assert r_md5.returncode == 2 and "MD5 mismatch" in r_md5.stderr, f"expected MD5 error: {r_md5.stderr}"
        assert bad_md5_snap.read_bytes() == before_md5, "failed MD5 reset must not alter snapshot"
        print("PASS factory_reset_rejects_bad_md5_unchanged")

        bad_tbl_dir = store / "inst-bad-tbl"
        bad_tbl_dir.mkdir(mode=0o700)
        bad_tbl_payload = bytearray(good_payload)
        bad_tbl_payload[0x8000:0x8002] = b"\x00\x00"  # break first entry magic
        bad_tbl_snap = bad_tbl_dir / "flash.wsf"
        write_wrapped_snapshot(bad_tbl_snap, bytes(bad_tbl_payload))
        before_tbl = bad_tbl_snap.read_bytes()
        r_tbl = run_cli(["--flash-store", str(store), "--instance", "inst-bad-tbl", "--factory-reset"])
        assert r_tbl.returncode == 2 and "invalid partition entry" in r_tbl.stderr, f"expected table error: {r_tbl.stderr}"
        assert bad_tbl_snap.read_bytes() == before_tbl, "failed malformed reset must not alter snapshot"
        print("PASS factory_reset_rejects_malformed_table_unchanged")

        # Valid offline --factory-reset: erases NVS only; firmware, ptable, and keep partition survive.
        fr = run_cli(["--flash-store", str(store), "--instance", "inst-a", "--factory-reset"])
        assert fr.returncode == 0, f"factory reset failed: {fr.stderr}"
        assert_contains(fr.stderr, "factory reset complete", "offline_factory_reset")
        after_fr = run_cli(["--flash-store", str(store), "--instance", "inst-a", "--max-seconds", "1"])
        assert after_fr.returncode == 0
        assert_contains(after_fr.stdout, "boot_count=1 label=default blob_ok=1 keep=PRESENT", "factory_reset_erased_nvs_kept_firmware_and_data")

        # 8. Offline --erase-flash: wipes entire 16 MiB payload to 0xff.
        er = run_cli(["--flash-store", str(store), "--instance", "inst-a", "--erase-flash"])
        assert er.returncode == 0, f"erase flash failed: {er.stderr}"
        assert_contains(er.stderr, "complete flash erase complete", "offline_erase_flash")
        raw = snap_a.read_bytes()
        assert raw[:8] == MAGIC and len(raw) == FLASH_SIZE + HEADER_LEN
        assert raw[HEADER_LEN:] == b"\xff" * FLASH_SIZE, "erased snapshot payload must be all 0xff"
        print("PASS erase_flash_all_0xff")

        # Re-seeding erased instance starts cleanly from scratch.
        reseed = run_cli(["--flash-store", str(store), "--instance", "inst-a", *seed_args(), "--max-seconds", "1"])
        assert reseed.returncode == 0
        assert_contains(reseed.stdout, "boot_count=1 label=default blob_ok=1 keep=INIT", "reseed_after_erase_clean")

    print("ALL M6 PERSISTENT FLASH AND NVS CHECKS PASSED")


if __name__ == "__main__":
    main()
