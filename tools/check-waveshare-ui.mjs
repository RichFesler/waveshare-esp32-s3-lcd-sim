// SPDX-License-Identifier: MIT
// Automated headless Chrome CDP verifier for the Waveshare ESP32-S3-LCD-1.47 browser UI (M4/M4.1).
// Requires Node 22+, Google Chrome/Chromium, built target/release/esp32sim, and built M4 firmware.
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdtempSync, writeFileSync } from 'node:fs';
import { rm } from 'node:fs/promises';
import { createServer } from 'node:net';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';
import { inflateSync } from 'node:zlib';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const rom = join(process.env.ESP32SIM_ROM_DIR || resolve(root, '../roms'), 'esp32s3_rev0_rom.elf');
const fw = join(root, 'examples/waveshare-s3-web/.pio/build/web');
const outDir = join(root, 'target');
const bin = join(root, 'target/release/esp32sim');

function freePort() {
  return new Promise((res, rej) => {
    const s = createServer();
    s.listen(0, '127.0.0.1', () => {
      const { port } = s.address();
      s.close(() => res(port));
    });
    s.on('error', rej);
  });
}

async function until(fn, label, tries = 240) {
  for (let i = 0; i < tries; i++) {
    try {
      const v = await fn();
      if (v) return v;
    } catch {}
    await sleep(50);
  }
  throw new Error(`timeout waiting for: ${label}`);
}

function decodePngRgba(buf) {
  assert.deepEqual([...buf.subarray(0, 8)], [137, 80, 78, 71, 13, 10, 26, 10], 'PNG magic');
  let pos = 8;
  let w = 0, h = 0, colorType = 0;
  const idat = [];
  while (pos < buf.length) {
    const len = buf.readUInt32BE(pos);
    const type = buf.subarray(pos + 4, pos + 8).toString('ascii');
    const data = buf.subarray(pos + 8, pos + 8 + len);
    pos += 12 + len;
    if (type === 'IHDR') {
      w = data.readUInt32BE(0);
      h = data.readUInt32BE(4);
      assert.equal(data[8], 8, '8-bit PNG');
      colorType = data[9];
    } else if (type === 'IDAT') {
      idat.push(data);
    } else if (type === 'IEND') {
      break;
    }
  }
  const bpp = colorType === 6 ? 4 : 3;
  const raw = inflateSync(Buffer.concat(idat));
  const stride = w * bpp;
  const out = new Uint8Array(w * h * 4);
  const paeth = (a, b, c) => {
    const p = a + b - c;
    const pa = Math.abs(p - a), pb = Math.abs(p - b), pc = Math.abs(p - c);
    return pa <= pb && pa <= pc ? a : pb <= pc ? b : c;
  };
  let prev = new Uint8Array(stride);
  for (let y = 0; y < h; y++) {
    const filter = raw[y * (stride + 1)];
    const row = new Uint8Array(stride);
    for (let i = 0; i < stride; i++) {
      const x = raw[y * (stride + 1) + 1 + i];
      const a = i >= bpp ? row[i - bpp] : 0;
      const b = prev[i];
      const c = i >= bpp ? prev[i - bpp] : 0;
      row[i] = filter === 0 ? x
        : filter === 1 ? (x + a) & 255
        : filter === 2 ? (x + b) & 255
        : filter === 3 ? (x + ((a + b) >> 1)) & 255
        : (x + paeth(a, b, c)) & 255;
    }
    for (let x = 0; x < w; x++) {
      out[(y * w + x) * 4] = row[x * bpp];
      out[(y * w + x) * 4 + 1] = row[x * bpp + 1];
      out[(y * w + x) * 4 + 2] = row[x * bpp + 2];
      out[(y * w + x) * 4 + 3] = 255;
    }
    prev = row;
  }
  return { w, h, data: out };
}

function rgb565ToRgb8(w) {
  return [((w >> 11) * 255 / 31) | 0, (((w >> 5) & 63) * 255 / 63) | 0, ((w & 31) * 255 / 31) | 0];
}

function expectedScene(x, y, pressed, light) {
  const BARS = [0xf800, 0x07e0, 0x001f, 0x07ff, 0xf81f, 0xffe0, 0xffff];
  let c = 0x0842;
  if (x < 10 && y < 6) c = 0xf800;
  else if (x >= 166 && y < 10) c = 0x07e0;
  else if (x < 14 && y >= 316) c = 0x001f;
  else if (x >= 168 && y >= 306) c = 0xffe0;
  else if (y >= 24 && y < 58 && x >= 16 && x < 156) c = pressed ? 0xf81f : 0x07ff;
  else if (y >= 96 && y < 224) c = BARS[Math.floor((x * 7) / 172)];
  else if (y >= 256 && y < 276 && x >= 24 && x < 148) c = pressed ? 0xffe0 : 0x07e0;
  if (light < 65535) {
    const s = (v) => Math.floor((v * light + 32767) / 65535);
    c = (s(c >> 11) << 11) | (s((c >> 5) & 63) << 5) | s(c & 31);
  }
  return rgb565ToRgb8(c);
}

const chromeDir = mkdtempSync(join(tmpdir(), 'ws-s3-ui-'));
const guiPort = await freePort();
const chrome = spawn(process.env.CHROME || 'google-chrome', [
  '--headless=new', '--disable-gpu', '--no-sandbox', '--no-first-run',
  '--disable-background-networking', `--user-data-dir=${chromeDir}`,
  '--remote-debugging-port=0', 'about:blank',
]);

let emu, cdp, chromeErr = '', emuErr = '';
const exceptions = [];
chrome.stderr.on('data', (d) => { chromeErr += d; });

try {
  emu = spawn(bin, [
    '--board', 'waveshare-esp32-s3-lcd-1.47', '--boot', 'rom', '--rom', rom,
    '--no-dump', '--console', 'uart0', '--web', String(guiPort), '--max-seconds', '120',
    '--bootloader', join(fw, 'bootloader.bin'),
    '--ptable', join(fw, 'partitions.bin'),
    '--app', join(fw, 'firmware.bin'),
  ]);
  emu.stderr.on('data', (d) => { emuErr += d; });
  emu.stdout.resume();
  await until(() => emuErr.includes('board UI:'), 'emu --web startup');

  // Verify default landing page and preserved upstream workbench route.
  const indexHtml = await (await fetch(`http://127.0.0.1:${guiPort}/`)).text();
  assert(indexHtml.includes('Waveshare ESP32-S3-LCD-1.47'), 'landing page should serve Waveshare UI');
  const wbHtml = await (await fetch(`http://127.0.0.1:${guiPort}/run.html`)).text();
  assert(wbHtml.includes('esp32sim'), '/run.html should still serve upstream workbench');

  const cdpPort = (await until(() => chromeErr.match(/127\.0\.0\.1:(\d+)/), 'chrome CDP port'))[1];
  const target = (await (await fetch(`http://127.0.0.1:${cdpPort}/json`)).json()).find((t) => t.type === 'page');
  cdp = new WebSocket(target.webSocketDebuggerUrl);
  await until(() => cdp.readyState === 1, 'CDP ws open');

  let seq = 0;
  const pending = new Map();
  cdp.onmessage = (ev) => {
    const m = JSON.parse(ev.data);
    if (m.id && pending.has(m.id)) {
      pending.get(m.id)(m.result);
      pending.delete(m.id);
    }
    if (m.method === 'Runtime.exceptionThrown') {
      exceptions.push(m.params.exceptionDetails.exception?.description || m.params.exceptionDetails.text);
    }
  };
  const call = (method, params = {}) => new Promise((res) => {
    const id = ++seq;
    pending.set(id, res);
    cdp.send(JSON.stringify({ id, method, params }));
  });
  const js = async (expression) => {
    const r = await call('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true });
    if (r?.exceptionDetails) {
      throw new Error(r.exceptionDetails.exception?.description || r.exceptionDetails.text);
    }
    return r.result.value;
  };
  const wait = (expr, label) => until(() => js(expr), label || expr);
  const resize = (width, height, mobile = false) =>
    call('Emulation.setDeviceMetricsOverride', { width, height, deviceScaleFactor: 1, mobile });
  const shot = async (name) => {
    await js('(() => { const l = document.getElementById("log"); if (l) l.scrollTop = l.scrollHeight; })()');
    await sleep(80);
    const { data } = await call('Page.captureScreenshot');
    writeFileSync(join(outDir, name), Buffer.from(data, 'base64'));
  };

  await call('Runtime.enable');
  await call('Page.enable');
  await resize(1280, 860, false);
  await call('Page.navigate', { url: `http://127.0.0.1:${guiPort}/` });

  // 1. Wait for live boot, canvas frame, RGB LED, and telemetry.
  await wait('document.getElementById("status")?.textContent === "Connected"', 'WS connected');
  await wait('document.getElementById("log")?.textContent.includes("M4 READY reset=1")', 'M4 READY');
  await wait('document.getElementById("tel-rgb-text")?.textContent === "0,220,255"', 'initial cyan LED');
  await wait('document.getElementById("tel-bl")?.textContent === "100%"', '100% backlight');
  await wait('document.getElementById("tel-res")?.textContent === "172×320"', '172x320 resolution');
  await wait('document.getElementById("capture")?.disabled === false', 'capture enabled');

  // Verify exact aspect ratio and no desktop overflow.
  const desktopGeo = await js(`(() => {
    const c = document.getElementById('screen');
    const r = c.getBoundingClientRect();
    return { cw: c.width, ch: c.height, rw: r.width, rh: r.height, sw: document.documentElement.scrollWidth, iw: window.innerWidth, log: document.getElementById('log').textContent };
  })()`);
  assert.equal(desktopGeo.cw, 172);
  assert.equal(desktopGeo.ch, 320);
  assert(Math.abs((desktopGeo.rw / desktopGeo.rh) - (172 / 320)) < 0.015, `aspect drift: ${desktopGeo.rw}x${desktopGeo.rh}`);
  assert(desktopGeo.sw <= desktopGeo.iw, `desktop horizontal overflow: ${desktopGeo.sw} > ${desktopGeo.iw}`);
  assert(desktopGeo.log.includes('boot:0xb (SPI_FAST_FLASH_BOOT)'), 'expected boot:0xb');

  // 2. Compare exported PNG pixel-for-pixel against emulator framebuffer expectations.
  const dataUrl = await js('document.getElementById("screen").toDataURL("image/png")');
  const pngBuf = Buffer.from(dataUrl.replace(/^data:image\/png;base64,/, ''), 'base64');
  const img = decodePngRgba(pngBuf);
  assert.equal(img.w, 172);
  assert.equal(img.h, 320);
  let mismatches = 0;
  for (let y = 0; y < 320; y++) {
    for (let x = 0; x < 172; x++) {
      const [wr, wg, wb] = expectedScene(x, y, false, 65535);
      const i = (y * 172 + x) * 4;
      if (img.data[i] !== wr || img.data[i + 1] !== wg || img.data[i + 2] !== wb) mismatches++;
    }
  }
  assert.equal(mismatches, 0, `idle PNG pixel mismatches: ${mismatches}`);
  console.log('PASS desktop_frame_png: 55040/55040 pixels match');
  await shot('m4-desktop.png');

  // 3. Enlarge display toggle.
  await js('document.getElementById("zoom").click()');
  assert.equal(await js('document.getElementById("zoom").getAttribute("aria-pressed")'), 'true');
  assert.equal(await js('getComputedStyle(document.getElementById("dongle-svg")).display'), 'none');
  const zoomGeo = await js('(() => { const r = document.getElementById("screen").getBoundingClientRect(); return { w: r.width, h: r.height }; })()');
  assert(zoomGeo.w > desktopGeo.rw, 'enlarged display should be wider');
  assert(Math.abs((zoomGeo.w / zoomGeo.h) - (172 / 320)) < 0.015, 'enlarged aspect ratio');
  await shot('m4-enlarged.png');
  await js('document.getElementById("zoom").click()');
  console.log('PASS enlarge_toggle');

  // 4. Collapsible serial console + pause/clear.
  await js('document.getElementById("collapse").click()');
  assert.equal(await js('document.getElementById("log").hidden'), true);
  assert.equal(await js('document.getElementById("collapse").getAttribute("aria-expanded")'), 'false');
  await js('document.getElementById("collapse").click()');
  assert.equal(await js('document.getElementById("log").hidden'), false);
  await js('document.getElementById("pause").click()');
  assert.equal(await js('document.getElementById("pause").textContent'), 'Resume');
  await js('document.getElementById("pause").click()');
  console.log('PASS serial_console_controls');

  // 5. BOOT press/hold -> magenta LED + 50% backlight + dimmed framebuffer.
  await js(`(() => {
    const b = document.getElementById('boot');
    b.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, button: 0, isPrimary: true, pointerId: 1 }));
  })()`);
  await wait('document.getElementById("log").textContent.includes("M4 BOOT:LOW count=1 bl=50")', 'BOOT press');
  await wait('document.getElementById("tel-rgb-text").textContent === "255,0,200"', 'magenta LED on hold');
  await wait('document.getElementById("tel-bl").textContent === "50%"', '50% backlight on hold');
  await wait('document.getElementById("tel-boot").textContent.startsWith("LOW")', 'BOOT telemetry LOW');
  const [er, eg, eb] = expectedScene(50, 40, true, 32768);
  await until(async () => {
    const heldUrl = await js('document.getElementById("screen").toDataURL("image/png")');
    const heldImg = decodePngRgba(Buffer.from(heldUrl.replace(/^data:image\/png;base64,/, ''), 'base64'));
    const hi = (40 * 172 + 50) * 4;
    return heldImg.data[hi] === er && heldImg.data[hi + 1] === eg && heldImg.data[hi + 2] === eb;
  }, 'dimmed magenta banner pixel');
  await shot('m4-boot-held.png');
  console.log('PASS boot_hold_led_and_pwm_dim');

  // 6. BOOT held during RESET -> ROM download mode (boot:0x3).
  await js('document.getElementById("rst").click()');
  await wait('document.getElementById("log").textContent.includes("boot:0x3 (DOWNLOAD(USB/UART0))")', 'ROM download mode');
  await wait('document.getElementById("log").textContent.includes("waiting for download")', 'waiting for download');
  // Release BOOT, confirm still in download mode telemetry updates to HIGH, then Reset back to flash.
  await js(`(() => {
    const b = document.getElementById('boot');
    b.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, button: 0, isPrimary: true, pointerId: 1 }));
  })()`);
  await wait('document.getElementById("tel-boot").textContent === "HIGH"', 'BOOT released in download mode');
  await js('document.getElementById("rst").click()');
  await wait('document.getElementById("log").textContent.split("M4 READY reset=1").length >= 3', 'returned to flash boot');
  console.log('PASS boot_held_reset_download_and_recovery');

  // 7. Power off / Power on cold cycle.
  await js('document.getElementById("power").click()');
  await wait('document.getElementById("status").textContent === "Powered off"', 'powered off status');
  assert.equal(await js('document.getElementById("boot").disabled'), true);
  assert.equal(await js('document.getElementById("rst").disabled'), true);
  assert.equal(await js('document.getElementById("tel-rgb-text").textContent'), 'off');
  await js('document.getElementById("power").click()');
  await wait('document.getElementById("status").textContent === "Connected"', 'powered back on');
  await wait('document.getElementById("log").textContent.split("M4 READY reset=1").length >= 4', 'cold boot after power on');
  await wait('document.getElementById("tel-rgb-text").textContent === "0,220,255"', 'LED restored by cold boot firmware');
  console.log('PASS power_off_and_cold_power_on');

  // 8. WebSocket reconnection preserves live view from hello snapshot.
  await js('socket.close()');
  await wait('document.getElementById("status").textContent === "Reconnecting"', 'reconnecting state');
  await wait('document.getElementById("status").textContent === "Connected"', 'reconnected');
  await wait('document.getElementById("tel-res").textContent === "172×320"', 'frame restored after reconnect');
  await wait('document.getElementById("tel-rgb-text").textContent === "0,220,255"', 'LED restored after reconnect');
  console.log('PASS websocket_reconnect');

  // 9. Mobile responsive layout check (390x844).
  await resize(390, 844, true);
  await sleep(150);
  const mobileGeo = await js(`(() => {
    const c = document.getElementById('screen').getBoundingClientRect();
    const b = document.getElementById('boot').getBoundingClientRect();
    const r = document.getElementById('rst').getBoundingClientRect();
    return {
      cw: c.width, ch: c.height,
      bw: b.width, bh: b.height,
      rw: r.width, rh: r.height,
      sw: document.documentElement.scrollWidth, iw: window.innerWidth,
    };
  })()`);
  assert(mobileGeo.sw <= mobileGeo.iw, `mobile horizontal overflow: ${mobileGeo.sw} > ${mobileGeo.iw}`);
  assert(Math.abs((mobileGeo.cw / mobileGeo.ch) - (172 / 320)) < 0.015, `mobile aspect drift: ${mobileGeo.cw}x${mobileGeo.ch}`);
  assert(mobileGeo.bw >= 44 && mobileGeo.bh >= 44, `BOOT touch target too small: ${mobileGeo.bw}x${mobileGeo.bh}`);
  assert(mobileGeo.rw >= 44 && mobileGeo.rh >= 44, `RST touch target too small: ${mobileGeo.rw}x${mobileGeo.rh}`);
  await shot('m4-mobile.png');
  console.log('PASS mobile_responsive_layout');

  // 10. BOOT release on pointercancel, window blur, and multi-client WS disconnect.
  await resize(1280, 860, false);
  await js(`(() => {
    const b = document.getElementById('boot');
    b.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, button: 0, isPrimary: true, pointerId: 1 }));
  })()`);
  await wait('document.getElementById("tel-boot").textContent.startsWith("LOW")', 'BOOT pressed for pointercancel');
  await js(`(() => {
    const b = document.getElementById('boot');
    b.dispatchEvent(new PointerEvent('pointercancel', { bubbles: true, button: 0, isPrimary: true, pointerId: 1 }));
  })()`);
  await wait('document.getElementById("tel-boot").textContent === "HIGH"', 'BOOT released on pointercancel');
  await wait('document.getElementById("tel-bl").textContent === "100%"', 'backlight restored on pointercancel');
  console.log('PASS boot_release_on_pointercancel');

  await js(`(() => {
    const b = document.getElementById('boot');
    b.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, button: 0, isPrimary: true, pointerId: 1 }));
  })()`);
  await wait('document.getElementById("tel-boot").textContent.startsWith("LOW")', 'BOOT pressed for blur');
  await js('window.dispatchEvent(new Event("blur"))');
  await wait('document.getElementById("tel-boot").textContent === "HIGH"', 'BOOT released on window blur');
  await wait('document.getElementById("tel-bl").textContent === "100%"', 'backlight restored on window blur');
  console.log('PASS boot_release_on_blur');

  const wsPeer = new WebSocket(`ws://127.0.0.1:${guiPort}/ws`, {
    headers: { Origin: `http://127.0.0.1:${guiPort}` },
  });
  await until(() => wsPeer.readyState === 1, 'second WS client open');
  wsPeer.send(JSON.stringify({ t: 'btn', pin: 0, v: 1 }));
  await wait('document.getElementById("tel-boot").textContent.startsWith("LOW")', 'BOOT held by second client');
  await wait('document.getElementById("tel-rgb-text").textContent === "255,0,200"', 'LED magenta from second client');
  wsPeer.close();
  await until(() => wsPeer.readyState === 3, 'second WS client closed');
  await wait('document.getElementById("tel-boot").textContent === "HIGH"', 'BOOT released on peer disconnect while browser stays connected');
  await wait('document.getElementById("tel-bl").textContent === "100%"', 'backlight restored on peer disconnect');
  assert.equal(await js('document.getElementById("status").textContent'), 'Connected');
  console.log('PASS boot_release_on_peer_disconnect_with_other_client');

  // 11. Simultaneous-client explicit release and disconnect retention (live server).
  const openWsPeer = async () => {
    const ws = new WebSocket(`ws://127.0.0.1:${guiPort}/ws`, {
      headers: { Origin: `http://127.0.0.1:${guiPort}` },
    });
    await until(() => ws.readyState === 1, 'ws peer open');
    return ws;
  };
  const peerA = await openWsPeer();
  const peerB = await openWsPeer();
  peerA.send(JSON.stringify({ t: 'btn', pin: 0, v: 1 }));
  peerB.send(JSON.stringify({ t: 'btn', pin: 0, v: 1 }));
  await wait('document.getElementById("tel-boot").textContent.startsWith("LOW")', 'BOOT held by A+B');
  peerA.send(JSON.stringify({ t: 'btn', pin: 0, v: 0 }));
  await sleep(250);
  assert(await js('document.getElementById("tel-boot").textContent.startsWith("LOW")'), 'explicit release from A must keep B hold');
  peerB.send(JSON.stringify({ t: 'btn', pin: 0, v: 0 }));
  await wait('document.getElementById("tel-boot").textContent === "HIGH"', 'explicit release from final holder B');
  peerA.send(JSON.stringify({ t: 'btn', pin: 0, v: 1 }));
  peerB.send(JSON.stringify({ t: 'btn', pin: 0, v: 1 }));
  await wait('document.getElementById("tel-boot").textContent.startsWith("LOW")', 'BOOT re-held by A+B');
  peerA.close();
  await until(() => peerA.readyState === 3, 'peerA closed');
  await sleep(250);
  assert(await js('document.getElementById("tel-boot").textContent.startsWith("LOW")'), 'A disconnect must keep B hold');
  peerB.close();
  await until(() => peerB.readyState === 3, 'peerB closed');
  await wait('document.getElementById("tel-boot").textContent === "HIGH"', 'final holder B disconnect releases BOOT');
  console.log('PASS boot_multi_holder_explicit_and_disconnect_release');

  // 12. RESET pointer deduplication, cancellation, and keyboard accessibility.
  await js(`(() => {
    window.__resetCount = 0;
    const orig = socket.send.bind(socket);
    socket.send = (data) => {
      if (typeof data === 'string' && data.includes('"t":"reset"')) window.__resetCount++;
      return orig(data);
    };
  })()`);
  const rstCenter = await js(`(() => {
    const r = document.getElementById('rst').getBoundingClientRect();
    return { x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2) };
  })()`);
  await call('Input.dispatchMouseEvent', { type: 'mousePressed', x: rstCenter.x, y: rstCenter.y, button: 'left', clickCount: 1 });
  await call('Input.dispatchMouseEvent', { type: 'mouseReleased', x: rstCenter.x, y: rstCenter.y, button: 'left', clickCount: 1 });
  await sleep(150);
  assert.equal(await js('window.__resetCount'), 1, 'mouse tap on RST must emit exactly one reset');
  console.log('PASS reset_single_mouse_activation');

  // pointercancel on RST must emit zero resets.
  await js(`(() => {
    const r = document.getElementById('rst');
    r.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, button: 0, isPrimary: true, pointerId: 9, pointerType: 'touch' }));
    r.dispatchEvent(new PointerEvent('pointercancel', { bubbles: true, button: 0, isPrimary: true, pointerId: 9, pointerType: 'touch' }));
    r.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, button: 0, isPrimary: true, pointerId: 9, pointerType: 'touch' }));
  })()`);
  await sleep(150);
  assert.equal(await js('window.__resetCount'), 1, 'cancelled pointer on RST must emit zero resets');
  console.log('PASS reset_pointer_cancel_no_reset');

  // Keyboard accessibility: focus RST and press Enter, then Space.
  await js('document.getElementById("rst").focus()');
  await call('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Enter', code: 'Enter', text: '\r', windowsVirtualKeyCode: 13 });
  await call('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13 });
  await sleep(150);
  assert.equal(await js('window.__resetCount'), 2, 'Enter on focused RST must emit exactly one reset');
  await call('Input.dispatchKeyEvent', { type: 'keyDown', key: ' ', code: 'Space', text: ' ', windowsVirtualKeyCode: 32 });
  await call('Input.dispatchKeyEvent', { type: 'keyUp', key: ' ', code: 'Space', windowsVirtualKeyCode: 32 });
  await sleep(150);
  assert.equal(await js('window.__resetCount'), 3, 'Space on focused RST must emit exactly one reset');
  console.log('PASS reset_keyboard_enter_and_space');

  // 13. Real mobile multi-touch (390x844): hold BOOT with finger 1, tap BOOT with finger 2,
  //     then tap RST with finger 3 (secondary touch pointer) to enter ROM download mode.
  await resize(390, 844, true);
  await call('Emulation.setTouchEmulationEnabled', { enabled: true, maxTouchPoints: 5 });
  await sleep(150);
  await wait('document.getElementById("tel-boot").textContent === "HIGH"', 'BOOT HIGH before multi-touch');
  const dlBefore = await js('document.getElementById("log").textContent.split("boot:0x3 (DOWNLOAD(USB/UART0))").length - 1');
  const resetsBeforeMt = await js('window.__resetCount');
  const mtPts = await js(`(() => {
    const b = document.getElementById('boot').getBoundingClientRect();
    const r = document.getElementById('rst').getBoundingClientRect();
    return {
      bx: Math.round(b.left + b.width / 2), by: Math.round(b.top + b.height / 2),
      rx: Math.round(r.left + r.width / 2), ry: Math.round(r.top + r.height / 2),
    };
  })()`);
  const f1 = { x: mtPts.bx, y: mtPts.by, id: 1 };
  const f2 = { x: mtPts.bx + 4, y: mtPts.by + 2, id: 2 };
  const f3 = { x: mtPts.rx, y: mtPts.ry, id: 3 };
  await call('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [f1] });
  await wait('document.getElementById("tel-boot").textContent.startsWith("LOW")', 'finger 1 BOOT LOW');
  await call('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [f2] });
  await sleep(60);
  await call('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [f2] });
  await sleep(200);
  assert(await js('document.getElementById("tel-boot").textContent.startsWith("LOW")'), 'secondary BOOT tap lift must keep finger 1 hold');
  await call('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [f3] });
  await sleep(60);
  await call('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [f3] });
  await wait(`document.getElementById("log").textContent.split("boot:0x3 (DOWNLOAD(USB/UART0))").length - 1 > ${dlBefore}`, 'multi-touch BOOT+RST download mode');
  assert.equal(await js('window.__resetCount'), resetsBeforeMt + 1, 'multi-touch BOOT+RST must emit exactly one reset');
  await call('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [f1] });
  await wait('document.getElementById("tel-boot").textContent === "HIGH"', 'finger 1 lift releases BOOT');
  console.log('PASS mobile_multitouch_boot_plus_rst_download');

  assert.equal(exceptions.length, 0, `JS exceptions: ${exceptions.join('; ')}`);
  console.log('ALL M4 BROWSER UI CHECKS PASSED');
} catch (err) {
  console.error('JS exceptions:', exceptions);
  console.error('emuErr:', emuErr.slice(-1000));
  throw err;
} finally {
  if (cdp) cdp.close();
  if (emu) emu.kill('SIGTERM');
  chrome.kill('SIGTERM');
  await new Promise((r) => {
    const t = setTimeout(r, 1000);
    chrome.once('exit', () => { clearTimeout(t); r(); });
  });
  await sleep(150);
  await rm(chromeDir, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
}
