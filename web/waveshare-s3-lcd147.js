// SPDX-License-Identifier: MIT
// Interactive Waveshare ESP32-S3-LCD-1.47 (SKU 28317) view for esp32sim.
// All displayed hardware state originates from the running emulator over /ws.
'use strict';

const byId = (id) => document.getElementById(id);
const device = byId('device');
const canvas = byId('screen');
const ctx = canvas.getContext('2d', { alpha: false });
const statusLine = byId('status');
const notice = byId('notice');
const zoomBtn = byId('zoom');
const captureBtn = byId('capture');
const resetBtn = byId('reset');
const powerBtn = byId('power');
const bootBtn = byId('boot');
const rstBtn = byId('rst');
const sourceSel = byId('source');
const pauseBtn = byId('pause');
const clearBtn = byId('clear');
const collapseBtn = byId('collapse');
const logEl = byId('log');
const ledEl = byId('led');
const ledGlowCore = byId('led-glow-core');
const ledGlowMid = byId('led-glow-mid');
const telRes = byId('tel-res');
const telBl = byId('tel-bl');
const telRgbText = byId('tel-rgb-text');
const telSwatch = byId('tel-swatch');
const telBoot = byId('tel-boot');
const telSim = byId('tel-sim');

let socket = null;
let boardName = null;
let powered = true;
let powerControlsEnabled = false;
let heldBoot = null;
let activeResetPointer = null;
let suppressResetClick = false;
let rstFlashTimer = null;
let paused = false;
let scrollScheduled = false;
let frameWidth = 0;
let frameHeight = 0;
let imageData = null;
let hasFrame = false;
let retryDelay = 250;
let lastDisplayState = null;
const serialByPort = new Map();

function setNotice(text) {
  notice.textContent = text || '';
  notice.hidden = !text;
}

function clearScreen() {
  if (canvas.width > 0 && canvas.height > 0) {
    ctx.fillStyle = '#000';
    ctx.fillRect(0, 0, canvas.width, canvas.height);
  }
}

function setLed(rgb) {
  const [r, g, b] = rgb;
  const on = powered && (r || g || b);
  const color = on ? `rgb(${r},${g},${b})` : 'rgb(11,13,16)';
  ledEl.style.fill = color;
  ledGlowCore.setAttribute('stop-color', `rgb(${r},${g},${b})`);
  ledGlowMid.setAttribute('stop-color', `rgb(${r},${g},${b})`);
  const intensity = on ? Math.max(r, g, b) / 255 : 0;
  ledGlowCore.setAttribute('stop-opacity', (0.72 * intensity).toFixed(3));
  ledGlowMid.setAttribute('stop-opacity', (0.28 * intensity).toFixed(3));
  telSwatch.style.background = on ? `rgb(${r},${g},${b})` : '#000';
  telRgbText.textContent = powered ? `${r},${g},${b}` : 'off';
}

function updateDisplayGeometry(w, h) {
  if (w === frameWidth && h === frameHeight && imageData) return;
  frameWidth = w;
  frameHeight = h;
  canvas.width = w;
  canvas.height = h;
  imageData = ctx.createImageData(w, h);
  device.style.setProperty('--panel-aspect', `${w} / ${h}`);
  telRes.textContent = `${w}×${h}`;
}

function renderDisplayFrame(buffer) {
  if (!powered || buffer.byteLength < 5) return;
  const view = new DataView(buffer);
  if (view.getUint8(0) !== 1) return;
  const w = view.getUint16(1, true);
  const h = view.getUint16(3, true);
  const expectedBytes = 5 + w * h * 2;
  if (w === 0 || h === 0 || buffer.byteLength !== expectedBytes) return;
  updateDisplayGeometry(w, h);
  const dst = imageData.data;
  for (let i = 5, p = 0; i < expectedBytes; i += 2) {
    const word = view.getUint16(i, true);
    dst[p++] = (((word >> 11) * 255) / 31) | 0;
    dst[p++] = ((((word >> 5) & 63) * 255) / 63) | 0;
    dst[p++] = (((word & 31) * 255) / 31) | 0;
    dst[p++] = 255;
  }
  ctx.putImageData(imageData, 0, 0);
  hasFrame = true;
  updateControlStates();
}

function updateBacklightTelemetry() {
  if (!powered) {
    telBl.textContent = 'off';
    return;
  }
  if (!Array.isArray(lastDisplayState) || lastDisplayState.length < 3) {
    telBl.textContent = '—';
    return;
  }
  const [on, sleeping, bright] = lastDisplayState;
  const pct = Math.round((bright * 100) / 255);
  if (sleeping) telBl.textContent = `${pct}% (sleep)`;
  else if (!on) telBl.textContent = `${pct}% (off)`;
  else telBl.textContent = `${pct}%`;
}

function updateControlStates() {
  const connected = socket && socket.readyState === WebSocket.OPEN && Boolean(boardName);
  const supported = boardName === 'waveshare-esp32-s3-lcd-1.47';
  const active = connected && supported && powered;

  device.classList.toggle('powered-off', connected && !powered);
  bootBtn.disabled = !active;
  rstBtn.disabled = !active;
  resetBtn.disabled = !active || !powerControlsEnabled;
  powerBtn.disabled = !connected || !supported || !powerControlsEnabled;
  powerBtn.textContent = powered ? 'Power off' : 'Power on';
  captureBtn.disabled = !hasFrame || !powered;
  zoomBtn.disabled = !connected;

  if (!active) {
    releaseBoot();
    cancelReset();
    device.classList.remove('down', 'long', 'rst-down');
    bootBtn.removeAttribute('aria-pressed');
  }
  if (connected && !supported) {
    setNotice(`Connected to ${boardName}. Open Workbench for this board.`);
  } else if (connected && !powered) {
    setNotice('Device powered off. Click Power on for a cold boot.');
  } else {
    setNotice('');
  }
}

function sendJson(msg) {
  if (!socket || socket.readyState !== WebSocket.OPEN) return false;
  socket.send(JSON.stringify(msg));
  return true;
}

function appendSerial(data, port) {
  if (port) {
    serialByPort.set(port, ((serialByPort.get(port) || '') + data).slice(-131072));
    if (port !== sourceSel.value) return;
  }
  if (scrollScheduled || paused) return;
  scrollScheduled = true;
  requestAnimationFrame(() => {
    scrollScheduled = false;
    if (paused) return;
    const follow = logEl.scrollHeight - logEl.clientHeight - logEl.scrollTop < 6;
    logEl.textContent = serialByPort.get(sourceSel.value) || '';
    if (follow) logEl.scrollTop = logEl.scrollHeight;
  });
}

function pressBoot(id) {
  if (bootBtn.disabled || heldBoot !== null) return;
  if (sendJson({ t: 'btn', pin: 0, v: 1 })) heldBoot = id;
}

function releaseBoot() {
  if (heldBoot === null) return;
  heldBoot = null;
  sendJson({ t: 'btn', pin: 0, v: 0 });
}

bootBtn.onpointerdown = (ev) => {
  if (ev.button !== 0 || !ev.isPrimary) return;
  bootBtn.setPointerCapture(ev.pointerId);
  pressBoot(ev.pointerId);
};
bootBtn.onpointerup = bootBtn.onpointercancel = bootBtn.onlostpointercapture = (ev) => {
  if (heldBoot === ev.pointerId) releaseBoot();
};
bootBtn.oncontextmenu = (ev) => ev.preventDefault();
bootBtn.onkeydown = (ev) => {
  if (ev.key !== ' ' && ev.key !== 'Enter') return;
  ev.preventDefault();
  if (!ev.repeat) pressBoot(ev.key);
};
bootBtn.onkeyup = (ev) => {
  if (heldBoot === ev.key) releaseBoot();
};
bootBtn.onblur = releaseBoot;
window.addEventListener('blur', releaseBoot);
window.addEventListener('pagehide', releaseBoot);
document.addEventListener('visibilitychange', () => {
  if (document.hidden) releaseBoot();
});

function triggerReset() {
  if (resetBtn.disabled) return;
  device.classList.add('rst-down');
  if (rstFlashTimer !== null) clearTimeout(rstFlashTimer);
  rstFlashTimer = setTimeout(() => {
    rstFlashTimer = null;
    if (activeResetPointer === null) device.classList.remove('rst-down');
  }, 160);
  sendJson({ t: 'reset' });
}

function cancelReset() {
  if (activeResetPointer === null) return;
  activeResetPointer = null;
  if (rstFlashTimer === null) device.classList.remove('rst-down');
}

resetBtn.onclick = triggerReset;
// Activate on pointer events rather than click alone: browsers omit the synthesized click
// event for secondary touch pointers, which would break two-finger BOOT + RST on mobile.
rstBtn.onpointerdown = (ev) => {
  if (rstBtn.disabled || activeResetPointer !== null) return;
  if (ev.pointerType === 'mouse' && ev.button !== 0) return;
  activeResetPointer = ev.pointerId;
  try {
    rstBtn.setPointerCapture(ev.pointerId);
  } catch {
    // Allow synthetic pointer events that lack an active capture target.
  }
  device.classList.add('rst-down');
};
rstBtn.onpointerup = (ev) => {
  if (activeResetPointer !== ev.pointerId) return;
  activeResetPointer = null;
  // Ignore the trailing synthesized click from mouse/primary-touch activation, but clear on
  // the next task because secondary touches never emit a click to consume this flag.
  suppressResetClick = true;
  setTimeout(() => { suppressResetClick = false; }, 0);
  triggerReset();
};
rstBtn.onpointercancel = rstBtn.onlostpointercapture = (ev) => {
  if (activeResetPointer === ev.pointerId) cancelReset();
};
rstBtn.oncontextmenu = (ev) => ev.preventDefault();
rstBtn.onblur = cancelReset;
rstBtn.onclick = (ev) => {
  // Keyboard Enter/Space and programmatic click() report detail === 0 and must always fire.
  if (ev.detail > 0 && suppressResetClick) {
    suppressResetClick = false;
    return;
  }
  triggerReset();
};
window.addEventListener('blur', cancelReset);
window.addEventListener('pagehide', cancelReset);
document.addEventListener('visibilitychange', () => {
  if (document.hidden) cancelReset();
});

powerBtn.onclick = () => {
  if (powerBtn.disabled) return;
  if (powered) releaseBoot();
  sendJson({ t: 'power', on: powered ? 0 : 1 });
};

zoomBtn.onclick = () => {
  const enlarged = device.classList.toggle('enlarged');
  zoomBtn.setAttribute('aria-pressed', String(enlarged));
  zoomBtn.textContent = enlarged ? 'Show device' : 'Enlarge display';
};

captureBtn.onclick = () => {
  if (!hasFrame || !powered) return;
  canvas.toBlob((blob) => {
    if (!blob) return;
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `waveshare-s3-lcd147-${Date.now()}.png`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }, 'image/png');
};

sourceSel.onchange = () => {
  logEl.textContent = '';
  appendSerial();
};

pauseBtn.onclick = () => {
  paused = !paused;
  pauseBtn.textContent = paused ? 'Resume' : 'Pause';
  appendSerial();
};

clearBtn.onclick = () => {
  serialByPort.delete(sourceSel.value);
  logEl.textContent = '';
};

collapseBtn.onclick = () => {
  const hidden = !logEl.hidden;
  logEl.hidden = hidden;
  pauseBtn.hidden = hidden;
  clearBtn.hidden = hidden;
  collapseBtn.textContent = hidden ? 'Expand' : 'Collapse';
  collapseBtn.setAttribute('aria-expanded', String(!hidden));
  if (!hidden) logEl.scrollTop = logEl.scrollHeight;
};

function updateStatus() {
  if (!socket || socket.readyState !== WebSocket.OPEN || !boardName) {
    statusLine.textContent = 'Reconnecting';
    statusLine.className = '';
  } else if (!powered) {
    statusLine.textContent = 'Powered off';
    statusLine.className = 'off';
  } else {
    statusLine.textContent = 'Connected';
    statusLine.className = 'online';
  }
}

function handleMessage(ev) {
  if (typeof ev.data !== 'string') {
    renderDisplayFrame(ev.data);
    return;
  }
  let msg;
  try {
    msg = JSON.parse(ev.data);
  } catch {
    return;
  }
  if (msg.t === 'serial') {
    appendSerial(msg.data, msg.src);
    return;
  }
  if (msg.t === 'board') {
    boardName = msg.name;
    retryDelay = 250;
    updateStatus();
    updateControlStates();
    return;
  }
  if (msg.t === 'power') {
    powered = Boolean(msg.on);
    powerControlsEnabled = Boolean(msg.enabled);
    if (!powered) {
      clearScreen();
      setLed([0, 0, 0]);
      telBoot.textContent = 'off';
    }
    updateBacklightTelemetry();
    updateStatus();
    updateControlStates();
    return;
  }
  if (msg.t === 'ring' && Array.isArray(msg.leds) && msg.leds[0]) {
    setLed(msg.leds[0]);
    return;
  }
  if (msg.t === 'boot') {
    const pressed = Boolean(msg.pressed);
    const heldMs = Number(msg.held_ms || 0);
    device.classList.toggle('down', powered && pressed);
    device.classList.toggle('long', powered && pressed && heldMs >= 1000);
    bootBtn.setAttribute('aria-pressed', String(pressed));
    telBoot.textContent = !powered ? 'off' : (pressed ? `LOW (${heldMs}ms)` : 'HIGH');
    return;
  }
  if (msg.t === 'stat') {
    if (!boardName) {
      retryDelay = 150;
      socket.close();
      return;
    }
    if (Array.isArray(msg.display)) {
      lastDisplayState = msg.display;
      updateBacklightTelemetry();
    }
    const t = typeof msg.time === 'number' ? msg.time.toFixed(2) + 's' : '—';
    const spd = typeof msg.speed === 'number' ? ` · ${msg.speed.toFixed(2)}×` : '';
    telSim.textContent = powered ? `${t}${spd}` : 'halted';
  }
}

function connect() {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  socket = new WebSocket(`${proto}//${location.host}/ws`);
  socket.binaryType = 'arraybuffer';
  socket.onopen = () => {
    serialByPort.clear();
    statusLine.textContent = 'Connecting';
    statusLine.className = '';
    appendSerial();
  };
  socket.onmessage = handleMessage;
  socket.onclose = () => {
    heldBoot = null;
    cancelReset();
    boardName = null;
    lastDisplayState = null;
    clearScreen();
    setLed([0, 0, 0]);
    telBl.textContent = '—';
    telBoot.textContent = '—';
    telSim.textContent = '—';
    updateStatus();
    updateControlStates();
    const wait = retryDelay;
    retryDelay = Math.min(2000, Math.round(retryDelay * 1.6));
    setTimeout(connect, wait);
  };
}

setLed([0, 0, 0]);
connect();
