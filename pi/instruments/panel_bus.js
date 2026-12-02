// Isolated Fieldbus panel (RS485 / Modbus RTU + CAN 2.0A/B) for the testbench dashboard.
// Served by hil-instruments (:8081), loaded by pi/dashboard_panels.py.
// Also decorates the slot card where the multi-interface bus adapter sits.
// Styling reuses portal classes (h2, .siggen-box); new classes use "bus-".
(function () {
'use strict';
const script = document.currentScript;
const API = script.src.replace(/\/panel\/bus\.js.*$/, '');
const mount = document.getElementById(script.dataset.mount || 'panel-bus');
if (!mount) return;

const MAX_ROWS = 500;
const ADAPTER_VIDPIDS = new Set(['1a86:55d5', '16d0:1261', '1209:2323']);
const BAUDS = [2400, 4800, 9600, 19200, 38400, 57600, 115200, 230400, 250000, 500000];
const FORMATS = ['8N1', '8E1', '8O1', '8N2'];
const CAN_RATES = [10000, 20000, 50000, 100000, 125000, 250000, 500000, 800000, 1000000];
const FCS = [
    [3,  'FC03 · Read Holding Regs'],
    [4,  'FC04 · Read Input Regs'],
    [1,  'FC01 · Read Coils'],
    [2,  'FC02 · Read Discrete Inputs'],
    [6,  'FC06 · Write Single Reg'],
    [5,  'FC05 · Write Single Coil'],
    [16, 'FC16 · Write Multiple Regs'],
    [15, 'FC15 · Write Multiple Coils'],
];

const css = `
.bus-top-tabs { display: flex; gap: 8px; margin-bottom: 12px; align-items: center; flex-wrap: wrap; }
.bus-bar { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin-bottom: 10px; font-size: 0.85em; }
.bus-bar label { color: #8ab; white-space: nowrap; }
.bus-bar select, .bus-bar input { background: #0a0a1a; color: #e6eef8; border: 1px solid #2a4070;
    border-radius: 5px; padding: 4px 8px; font-size: 0.94em; font-family: inherit; }
.bus-bar input[type=number] { width: 78px; }
.bus-bar input.wide { flex: 1; min-width: 180px; font-family: monospace; }
.bus-bar label.chk { display: inline-flex; align-items: center; gap: 4px; color: #cfe; cursor: pointer; }
.bus-btn { background: #0f3460; color: #cfe; border: 1px solid #2a4070; border-radius: 5px;
    padding: 5px 10px; font-size: 0.84em; font-weight: bold; cursor: pointer; white-space: nowrap; }
.bus-btn:hover { border-color: #00d4ff; color: #fff; }
.bus-btn:disabled { opacity: 0.45; cursor: default; }
.bus-btn.primary { background: #0078d4; border-color: #1a8fe3; color: #fff; }
.bus-btn.go { background: #28a745; border-color: #28a745; color: #fff; }
.bus-btn.stop { background: #c0392b; border-color: #e74c3c; color: #fff; }
.bus-btn.on { background: #00d4ff; color: #0a1426; border-color: #00d4ff; }
.bus-pill { display: inline-flex; align-items: center; gap: 5px; padding: 3px 9px; border-radius: 12px;
    font-size: 0.82em; font-weight: bold; background: #16213e; color: #9ab; border: 1px solid #2a4070; }
.bus-pill.ok { background: rgba(46,204,113,0.16); color: #2ecc71; border-color: #2ecc71; }
.bus-pill.warn { background: rgba(230,126,34,0.18); color: #f5b041; border-color: #e67e22; }
.bus-pill.bad { background: rgba(231,76,60,0.2); color: #ff6b6b; border-color: #e74c3c; }
.bus-pill.info { background: rgba(0,212,255,0.14); color: #00d4ff; border-color: #00d4ff; }
.bus-subtabs { display: flex; gap: 6px; margin-bottom: 10px; border-bottom: 1px solid #0f3460; padding-bottom: 8px; flex-wrap: wrap; }
.bus-card { background: #0d1528; border: 1px solid #0f3460; border-radius: 8px; padding: 10px 12px; margin-bottom: 10px; }
.bus-card h3 { margin: 0 0 8px; font-size: 0.9em; color: #8ab; font-weight: bold; display: flex; justify-content: space-between; }
.bus-out { background: #070912; border: 1px solid #16264a; border-radius: 6px; padding: 6px 10px;
    font-family: 'Consolas', 'DejaVu Sans Mono', monospace; font-size: 0.84em; color: #7dcea0; min-height: 28px; white-space: pre-wrap; }
.bus-out.err { color: #ff6b6b; }
.bus-tbl-wrap { background: #070912; border: 1px solid #16264a; border-radius: 6px; height: 260px; min-height: 150px;
    max-height: 60vh; resize: vertical; overflow: auto; }
.bus-tbl { width: 100%; border-collapse: collapse; font-family: 'Consolas', 'DejaVu Sans Mono', monospace; font-size: 12px; }
.bus-tbl th { position: sticky; top: 0; background: #101c38; color: #8ab; text-align: left; padding: 4px 7px;
    border-bottom: 1px solid #1c3260; font-weight: normal; white-space: nowrap; }
.bus-tbl td { padding: 3px 7px; border-bottom: 1px solid #0f1930; color: #d8e2f0; white-space: nowrap; }
.bus-tbl tr.tx td.dir { color: #00d4ff; font-weight: bold; }
.bus-tbl tr.rx td.dir { color: #2ecc71; font-weight: bold; }
.bus-tbl td.crc-ok { color: #2ecc71; }
.bus-tbl td.crc-bad { color: #ff6b6b; font-weight: bold; }
.bus-tbl td.exc { color: #f5b041; font-weight: bold; }
.bus-tbl td.hex { color: #90b8e0; max-width: 340px; overflow: hidden; text-overflow: ellipsis; }
.bus-byte { display: inline-block; padding: 0 2px; border-radius: 3px; }
.bus-byte.chg { background: rgba(241,196,15,0.28); color: #f9e79f; font-weight: bold; }
.bus-foot { display: flex; justify-content: space-between; gap: 8px; flex-wrap: wrap; color: #6c7f99; font-size: 0.78em; margin-top: 6px; }
.bus-foot .err { color: #ff6b6b; }
.slot.bus-slot { border-color: #00d4ff55; }
.slot .status.bus-instr { background: #0f3460; color: #00d4ff; }
.slot .status.bus-active { background: #2ecc71; color: #0a1426; }
.slot .bus-sinfo div { margin: 2px 0; }
.slot .bus-sinfo .k { color: #8ab; }
.slot .bus-sinfo .d { color: #667; }
.slot .bus-sinfo .h { color: #8ab; font-size: 0.78em; text-transform: uppercase; letter-spacing: 0.05em;
    margin-top: 8px; border-top: 1px solid #0f3460; padding-top: 6px; }
.slot .url-box.bus-open { cursor: pointer; color: #00d4ff; }
.slot .url-box.bus-open:hover { background: #0f3460; }
`;
const style = document.createElement('style');
style.textContent = css;
document.head.appendChild(style);

mount.innerHTML = `
<h2>Fieldbus — RS485 / Modbus &amp; CAN <span style="color:#8ab;font-size:0.6em">isolated bench bus lab</span></h2>
<div class="siggen-box">
  <div class="bus-top-tabs">
    <button type="button" class="bus-btn on" id="bus-main-rs485">RS485 / Modbus RTU</button>
    <button type="button" class="bus-btn" id="bus-main-can">CAN 2.0A/B</button>
    <span style="flex:1"></span>
    <span class="bus-pill warn" title="Physical DIP switches (SW3) control 120 ohm CAN/RS485 termination and bias; all isolated ports share one GND_ISO.">SW3 term/bias manual · shared GND_ISO</span>
  </div>

  <!-- ═══ TAB 1: RS485 / MODBUS RTU ═══ -->
  <div id="bus-sec-rs485">
    <div class="bus-bar">
      <span class="bus-pill" id="bus-hw">Checking…</span>
      <span class="bus-pill" id="bus-mode">idle</span>
      <span style="flex:1"></span>
      <span id="bus-cnt" style="color:#8ab;font-family:monospace">TX 0 · RX 0</span>
    </div>
    <div class="bus-bar">
      <label>Baud</label>
      <select id="bus-baud">${BAUDS.map(b => `<option value="${b}">${b}</option>`).join('')}</select>
      <label>Format</label>
      <select id="bus-fmt">${FORMATS.map(f => `<option value="${f}">${f}</option>`).join('')}</select>
      <label>Inter-frame ms</label>
      <input type="number" id="bus-ifm" min="0" max="5000" step="1" value="20">
      <button type="button" class="bus-btn primary" id="bus-cfg-go">Apply</button>
    </div>

    <div class="bus-subtabs">
      <button type="button" class="bus-btn on" id="bus-tab-master">Modbus Master / Raw TX</button>
      <button type="button" class="bus-btn" id="bus-tab-slave">Modbus Slave Simulator</button>
    </div>

    <div id="bus-view-master" class="bus-card">
      <h3><span>Modbus RTU Master</span><span style="color:#6c7f99;font-weight:normal">CRC-16 automatic</span></h3>
      <div class="bus-bar">
        <label>Unit</label><input type="number" id="mb-unit" min="0" max="247" value="1">
        <label>Function</label>
        <select id="mb-fc">${FCS.map(([k, v]) => `<option value="${k}">${v}</option>`).join('')}</select>
        <label>Addr</label><input type="number" id="mb-addr" min="0" max="65535" value="0">
        <label id="mb-cnt-lbl">Count</label><input type="text" id="mb-arg" value="2" style="width:130px;font-family:monospace" title="Register/coil count for reads, or comma-separated values for writes">
        <label>Timeout ms</label><input type="number" id="mb-tmo" min="20" max="15000" value="500">
        <button type="button" class="bus-btn go" id="mb-go">Send Modbus</button>
      </div>
      <div class="bus-bar">
        <label>Raw Hex</label>
        <input type="text" class="wide" id="bus-raw-in" placeholder="e.g. 01 03 00 00 00 02 C4 0B (non-Modbus or manual CRC)">
        <button type="button" class="bus-btn" id="bus-raw-go">Send Raw</button>
      </div>
      <div class="bus-out" id="bus-master-out">—</div>
    </div>

    <div id="bus-view-slave" class="bus-card" style="display:none">
      <h3><span>Modbus RTU Slave Simulator &amp; Fault Injection</span><span id="sl-state" style="color:#8ab">stopped</span></h3>
      <div class="bus-bar">
        <button type="button" class="bus-btn go" id="sl-toggle">Enable Slave</button>
        <label>Unit ID</label><input type="number" id="sl-unit" min="1" max="247" value="1">
        <label>Bank</label>
        <select id="sl-bank">
          <option value="holding">Holding Regs (FC03/06/16)</option>
          <option value="input">Input Regs (FC04)</option>
          <option value="coils">Coils (FC01/05/15)</option>
          <option value="discrete">Discrete Inputs (FC02)</option>
        </select>
        <input type="text" class="wide" id="sl-pairs" placeholder="addr=val pairs, e.g. 0=100, 1=250, 2=42">
        <button type="button" class="bus-btn primary" id="sl-set">Set Regs</button>
      </div>
      <div class="bus-bar">
        <label>Fault injection:</label>
        <label>Delay ms</label><input type="number" id="sl-delay" min="0" max="10000" value="0">
        <label>Drop next</label><input type="number" id="sl-drop" min="0" max="100" value="0">
        <label>Bad CRC next</label><input type="number" id="sl-badcrc" min="0" max="100" value="0">
        <label>Exception</label>
        <select id="sl-exc">
          <option value="0">None</option>
          <option value="1">01 Illegal Function</option>
          <option value="2">02 Illegal Data Address</option>
          <option value="3">03 Illegal Data Value</option>
          <option value="4">04 Slave Failure</option>
        </select>
        <label>Count</label><input type="number" id="sl-excn" min="0" max="100" value="1">
        <button type="button" class="bus-btn" id="sl-fault-go">Apply Faults</button>
      </div>
      <div class="bus-out" id="sl-map">No virtual slave registers configured yet.</div>
    </div>

    <div class="bus-bar" style="margin-bottom:6px">
      <strong style="color:#cfe">Live Bus Sniffer</strong>
      <button type="button" class="bus-btn" id="bus-pause">⏸ Pause</button>
      <button type="button" class="bus-btn" id="bus-clear">Clear</button>
      <button type="button" class="bus-btn on" id="bus-autoscroll">Auto-scroll</button>
      <button type="button" class="bus-btn" id="bus-csv">Export CSV</button>
      <span style="flex:1"></span>
      <span id="bus-rows" style="color:#6c7f99;font-family:monospace">0 frames</span>
    </div>
    <div class="bus-tbl-wrap" id="bus-wrap">
      <table class="bus-tbl">
        <thead><tr><th>Time</th><th>Dir</th><th>Src</th><th>Unit</th><th>FC</th><th>Decoded</th><th>CRC</th><th>ms</th><th>Raw Hex</th></tr></thead>
        <tbody id="bus-tbody"></tbody>
      </table>
    </div>
    <div class="bus-foot"><span id="bus-info">—</span><span id="bus-err"></span></div>
  </div>

  <!-- ═══ TAB 2: CAN 2.0A/B ═══ -->
  <div id="bus-sec-can" style="display:none">
    <div class="bus-bar">
      <span class="bus-pill" id="can-hw">Checking…</span>
      <span class="bus-pill" id="can-state">DOWN</span>
      <span style="flex:1"></span>
      <span id="can-cnt" style="color:#8ab;font-family:monospace">TX 0 · RX 0</span>
    </div>
    <div class="bus-bar">
      <button type="button" class="bus-btn go" id="can-toggle">Bring UP</button>
      <label>Bitrate</label>
      <select id="can-rate">${CAN_RATES.map(r => `<option value="${r}"${r === 500000 ? ' selected' : ''}>${r >= 1000000 ? (r / 1000000) + ' Mbps' : (r / 1000) + ' kbps'}</option>`).join('')}</select>
      <label class="chk"><input type="checkbox" id="can-lo"> Listen-only</label>
      <label class="chk"><input type="checkbox" id="can-lb"> Loopback (gs_usb)</label>
    </div>

    <div class="bus-subtabs">
      <button type="button" class="bus-btn on" id="can-sub-tx">Send &amp; Periodic TX</button>
      <button type="button" class="bus-btn" id="can-sub-resp">Virtual ECU / OBD-II Responder</button>
    </div>

    <div id="can-view-tx" class="bus-card">
      <h3><span>Transmit CAN 2.0A/B Frame</span><span style="color:#6c7f99;font-weight:normal">max 8 bytes</span></h3>
      <div class="bus-bar">
        <label>ID</label><input type="text" id="can-tx-id" value="0x123" style="width:96px;font-family:monospace">
        <label>Data (hex)</label><input type="text" class="wide" id="can-tx-data" value="11 22 33 44" placeholder="up to 8 hex bytes">
        <label class="chk"><input type="checkbox" id="can-tx-ext"> EXT</label>
        <label class="chk"><input type="checkbox" id="can-tx-rtr"> RTR</label>
        <button type="button" class="bus-btn go" id="can-tx-go">Send</button>
      </div>
      <div class="bus-bar">
        <label>Cyclic name</label><input type="text" id="can-cyc-name" value="job1" style="width:86px">
        <label>Period ms</label><input type="number" id="can-cyc-ms" min="10" max="60000" value="200">
        <button type="button" class="bus-btn primary" id="can-cyc-add">Start Periodic</button>
        <button type="button" class="bus-btn stop" id="can-cyc-clr">Stop All</button>
      </div>
      <div class="bus-out" id="can-jobs">No active periodic TX jobs.</div>
    </div>

    <div id="can-view-resp" class="bus-card" style="display:none">
      <h3><span>Virtual ECU / OBD-II Auto-Responder</span><span style="color:#6c7f99;font-weight:normal">&lt; 2 ms on-Pi turnaround</span></h3>
      <div class="bus-bar">
        <label>Name</label><input type="text" id="can-r-name" value="obd_rpm" style="width:90px">
        <label>Match ID</label><input type="text" id="can-r-mid" value="0x7DF" style="width:80px;font-family:monospace">
        <label>Prefix hex</label><input type="text" id="can-r-mpref" value="02 01 0C" style="width:110px;font-family:monospace">
        <label>Reply ID</label><input type="text" id="can-r-rid" value="0x7E8" style="width:80px;font-family:monospace">
        <label>Reply hex</label><input type="text" class="wide" id="can-r-rdata" value="04 41 0C 1A F8 00 00 00">
      </div>
      <div class="bus-bar">
        <label>Delay ms</label><input type="number" id="can-r-delay" min="0" max="10000" value="0">
        <label>Drop next</label><input type="number" id="can-r-drop" min="0" max="100" value="0">
        <button type="button" class="bus-btn primary" id="can-r-add">Add / Update Rule</button>
        <button type="button" class="bus-btn stop" id="can-r-clr">Clear All Rules</button>
      </div>
      <div class="bus-out" id="can-rules">No responder rules configured.</div>
    </div>

    <div class="bus-bar" style="margin-bottom:6px">
      <strong style="color:#cfe">Live CAN Monitor</strong>
      <button type="button" class="bus-btn on" id="can-mode-trace">Trace</button>
      <button type="button" class="bus-btn" id="can-mode-matrix">Live Matrix</button>
      <button type="button" class="bus-btn" id="can-pause">⏸ Pause</button>
      <button type="button" class="bus-btn" id="can-clear">Clear</button>
      <input type="text" id="can-filter" placeholder="Filter ID (e.g. 7E8)" style="width:130px;font-family:monospace">
      <button type="button" class="bus-btn" id="can-csv">Export CSV</button>
      <span style="flex:1"></span>
      <span id="can-rows" style="color:#6c7f99;font-family:monospace">0 frames</span>
    </div>
    <div class="bus-tbl-wrap" id="can-wrap">
      <table class="bus-tbl" id="can-tbl-trace">
        <thead><tr><th>Time</th><th>Dir</th><th>Src</th><th>ID</th><th>Type</th><th>DLC</th><th>Data (Hex)</th><th>ASCII</th></tr></thead>
        <tbody id="can-tbody"></tbody>
      </table>
      <table class="bus-tbl" id="can-tbl-matrix" style="display:none">
        <thead><tr><th>ID</th><th>Type</th><th>Count</th><th>Δt ms</th><th>DLC</th><th>Data (changed bytes highlighted)</th><th>ASCII</th></tr></thead>
        <tbody id="can-mbody"></tbody>
      </table>
    </div>
    <div class="bus-foot"><span id="can-info">—</span><span id="can-err"></span></div>
  </div>
</div>`;

const $ = id => document.getElementById(id);
const esc = s => String(s === null || s === undefined ? '' : s)
    .replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));

function fmtTs(ms) {
    const d = new Date(ms);
    const p2 = n => String(n).padStart(2, '0');
    const p3 = n => String(n).padStart(3, '0');
    return `${p2(d.getHours())}:${p2(d.getMinutes())}:${p2(d.getSeconds())}.${p3(d.getMilliseconds())}`;
}
function hexToAscii(hexStr) {
    if (!hexStr) return '';
    return hexStr.split(/\s+/).filter(Boolean).map(h => {
        const b = parseInt(h, 16);
        return (b >= 32 && b <= 126) ? String.fromCharCode(b) : '.';
    }).join('');
}

let rsStatus = null, canStatus = null;
let visible = true, mainTab = 'rs485';
let rsPaused = false, rsAutoScroll = true, rsFrames = [], rsSse = null, rsRetry = null;
let canPaused = false, canView = 'trace', canFrames = [], canMatrix = new Map(), canSse = null, canRetry = null;
let lastSlots = null;

async function api(path, body) {
    const r = await fetch(API + path, body === undefined ? {} :
        {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
    const j = await r.json();
    if (!j.ok) throw new Error(j.error || ('HTTP ' + r.status));
    return j;
}
function setRsErr(msg) { $('bus-err').textContent = msg || ''; $('bus-err').className = msg ? 'err' : ''; }
function setCanErr(msg) { $('can-err').textContent = msg || ''; $('can-err').className = msg ? 'err' : ''; }

// ── Top-level tab switch (only keep SSE open for active tab) ──────────────
function selectMainTab(tab) {
    mainTab = tab;
    $('bus-main-rs485').classList.toggle('on', tab === 'rs485');
    $('bus-main-can').classList.toggle('on', tab === 'can');
    $('bus-sec-rs485').style.display = tab === 'rs485' ? '' : 'none';
    $('bus-sec-can').style.display = tab === 'can' ? '' : 'none';
    syncStreams();
}
$('bus-main-rs485').onclick = () => selectMainTab('rs485');
$('bus-main-can').onclick = () => selectMainTab('can');

function closeRsSse() { clearTimeout(rsRetry); rsRetry = null; if (rsSse) { try { rsSse.close(); } catch (e) {} rsSse = null; } }
function closeCanSse() { clearTimeout(canRetry); canRetry = null; if (canSse) { try { canSse.close(); } catch (e) {} canSse = null; } }

function syncStreams() {
    if (!visible) { closeRsSse(); closeCanSse(); return; }
    if (mainTab === 'rs485') { closeCanSse(); openRsSse(); }
    else { closeRsSse(); openCanSse(); }
}

// ── RS485 / Modbus rendering & SSE ────────────────────────────────────────
function renderRsStatus(s) {
    rsStatus = s;
    const hw = $('bus-hw');
    hw.className = 'bus-pill ' + (s.present ? 'ok' : 'bad');
    hw.textContent = s.present ? ('RS485 ready · ' + (s.symlink || s.device)) : 'RS485 not detected';
    const mode = $('bus-mode');
    mode.className = 'bus-pill ' + (s.mode === 'slave' ? 'info' : (s.mode === 'sniffer' ? 'ok' : ''));
    mode.textContent = 'Mode: ' + s.mode;
    const c = s.counters || {};
    $('bus-cnt').textContent = `TX ${c.tx_frames || 0} · RX ${c.rx_frames || 0} · CRC err ${c.crc_errors || 0} · TMO ${c.timeouts || 0}`;
    if (document.activeElement !== $('bus-baud')) $('bus-baud').value = String(s.baud);
    const fmt = `${s.bytesize}${s.parity}${s.stopbits}`;
    if (document.activeElement !== $('bus-fmt') && FORMATS.includes(fmt)) $('bus-fmt').value = fmt;
    if (document.activeElement !== $('bus-ifm')) $('bus-ifm').value = String(s.inter_frame_ms);

    const sl = s.slave || {};
    $('sl-toggle').className = 'bus-btn ' + (sl.enabled ? 'stop' : 'go');
    $('sl-toggle').textContent = sl.enabled ? 'Stop Slave' : 'Enable Slave';
    $('sl-state').textContent = sl.enabled ? 'RUNNING' : 'stopped';
    $('sl-state').style.color = sl.enabled ? '#2ecc71' : '#8ab';
    const units = sl.units || {};
    const fltActive = Object.entries(sl.fault || {}).filter(([, v]) => v > 0).map(([k, v]) => `${k}=${v}`).join(', ');
    $('sl-map').textContent = (Object.keys(units).length ? JSON.stringify(units) : 'No virtual slave registers configured yet.') +
        (fltActive ? '\nActive faults: ' + fltActive : '');
    $('bus-info').textContent = `${s.device || '—'} · ${s.baud} ${fmt} · T3.5 ${s.silent_ms} ms`;
    if (lastSlots) decorateSlots(lastSlots);
}

function summarizeModbus(m) {
    if (!m) return '—';
    if (m.exception) return `EXC ${m.exception}: ${m.exception_name}`;
    const parts = [];
    if (m.address !== undefined) parts.push(`@${m.address}`);
    if (m.count !== undefined) parts.push(`n=${m.count}`);
    if (m.value !== undefined) parts.push(`val=${m.value}`);
    if (Array.isArray(m.values)) parts.push(`[${m.values.slice(0, 10).join(', ')}${m.values.length > 10 ? ', …' : ''}]`);
    return parts.join(' ') || m.kind || '—';
}

function appendRsRow(f) {
    rsFrames.push(f);
    if (rsFrames.length > MAX_ROWS) rsFrames.shift();
    const tbody = $('bus-tbody');
    const tr = document.createElement('tr');
    tr.className = f.dir === 'tx' ? 'tx' : 'rx';
    const m = f.modbus;
    const crcCell = m ? `<td class="${m.crc_ok ? 'crc-ok' : 'crc-bad'}">${m.crc_ok ? 'OK' : 'BAD'}</td>` : '<td>—</td>';
    const note = f.note ? ` (${f.note})` : '';
    tr.innerHTML =
        `<td>${fmtTs(f.ts_ms)}</td><td class="dir">${esc((f.dir || '').toUpperCase())}</td>` +
        `<td>${esc(f.source || '')}</td><td>${m ? esc(m.unit) : '—'}</td><td>${m ? 'FC' + esc(m.fc) : '—'}</td>` +
        `<td class="${m && m.exception ? 'exc' : ''}">${esc(summarizeModbus(m) + note)}</td>` +
        crcCell + `<td>${f.latency_ms !== undefined ? f.latency_ms.toFixed(1) : '—'}</td>` +
        `<td class="hex" title="${esc(f.hex)}">${esc(f.hex)}</td>`;
    tbody.appendChild(tr);
    while (tbody.childElementCount > MAX_ROWS) tbody.firstElementChild.remove();
    $('bus-rows').textContent = `${rsFrames.length} frames`;
    if (rsAutoScroll) $('bus-wrap').scrollTop = $('bus-wrap').scrollHeight;
}

function openRsSse() {
    if (rsSse) return;
    const es = new EventSource(API + '/api/rs485/stream?backlog=100');
    rsSse = es;
    es.addEventListener('status', ev => { try { renderRsStatus(JSON.parse(ev.data)); setRsErr(''); } catch (e) {} });
    es.addEventListener('backlog', ev => { try { const j = JSON.parse(ev.data); if (!rsFrames.length && Array.isArray(j.frames)) j.frames.forEach(appendRsRow); } catch (e) {} });
    es.addEventListener('frame', ev => { if (!rsPaused) try { appendRsRow(JSON.parse(ev.data)); } catch (e) {} });
    es.onerror = () => { if (es.readyState === EventSource.CLOSED && rsSse === es) { rsSse = null; rsRetry = setTimeout(openRsSse, 3000); } };
}

// ── CAN 2.0A/B rendering & SSE ────────────────────────────────────────────
function renderCanStatus(s) {
    canStatus = s;
    const hw = $('can-hw');
    hw.className = 'bus-pill ' + (s.present ? 'ok' : 'bad');
    hw.textContent = s.present
        ? `CAN ready · ${s.backend || ''}${s.fw_version ? ' ' + s.fw_version : ''} (${s.symlink || s.device})`
        : 'CAN adapter not detected';
    const st = $('can-state');
    st.className = 'bus-pill ' + (s.up ? (s.bus_state === 'ERROR-ACTIVE' || s.bus_state === 'UP' ? 'ok' : 'warn') : '');
    st.textContent = s.up ? `${s.bus_state} · ${s.bitrate >= 1000000 ? (s.bitrate / 1000000) + 'M' : (s.bitrate / 1000) + 'k'}` : 'DOWN';
    const c = s.counters || {};
    $('can-cnt').textContent = `TX ${c.tx_frames || 0} · RX ${c.rx_frames || 0} · Resp ${c.responder_replies || 0} · Err ${c.tx_errors || 0}`;
    const btn = $('can-toggle');
    btn.className = 'bus-btn ' + (s.up ? 'stop' : 'go');
    btn.textContent = s.up ? 'Bring DOWN' : 'Bring UP';
    if (document.activeElement !== $('can-rate')) $('can-rate').value = String(s.bitrate);
    $('can-lo').checked = !!s.listen_only;
    $('can-lb').checked = !!s.loopback;
    const jobs = s.periodic || [];
    $('can-jobs').textContent = jobs.length
        ? jobs.map(j => `${j.name}: ${j.id_hex} [${j.data}] every ${j.period_ms} ms (sent ${j.sent})`).join('\n')
        : 'No active periodic TX jobs.';
    const rules = s.responders || [];
    $('can-rules').textContent = rules.length
        ? rules.map(r => `${r.name} [${r.enabled ? 'ON' : 'OFF'}]: ${r.match_id_hex} ${r.match_data_prefix || '*'} -> ${r.reply_id_hex} [${r.reply_data}] (hits=${r.hits}${r.delay_ms ? ', delay=' + r.delay_ms + 'ms' : ''}${r.drop_next ? ', drop=' + r.drop_next : ''})`).join('\n')
        : 'No responder rules configured.';
    const fl = (s.error_flags || []).join(', ');
    $('can-info').textContent = `${s.device || '—'} · backend=${s.backend || '—'}${fl ? ' · flags: ' + fl : ''}`;
    if (lastSlots) decorateSlots(lastSlots);
}

function canMatchesFilter(f) {
    const q = ($('can-filter').value || '').trim().toLowerCase().replace(/^0x/, '');
    if (!q) return true;
    return (f.id_hex || '').toLowerCase().includes(q) || (f.data || '').toLowerCase().includes(q);
}

function appendCanFrame(f) {
    canFrames.push(f);
    if (canFrames.length > MAX_ROWS) canFrames.shift();
    // Update Live Matrix entry
    const key = (f.extended ? 'E:' : 'S:') + f.id_hex;
    const prev = canMatrix.get(key);
    const bytes = f.data ? f.data.split(/\s+/).filter(Boolean) : [];
    const prevBytes = prev ? prev.bytes : bytes;
    const chgMask = bytes.map((b, i) => prev ? b !== prevBytes[i] : false);
    canMatrix.set(key, {
        id_hex: f.id_hex, extended: f.extended, rtr: f.rtr, dlc: f.dlc,
        bytes, chgMask, data: f.data,
        count: (prev ? prev.count : 0) + 1,
        dt: prev ? (f.ts_ms - prev.ts_ms) : null,
        ts_ms: f.ts_ms,
    });
    if (canView === 'trace') {
        if (canMatchesFilter(f)) appendCanTraceRow(f);
    } else {
        renderCanMatrix();
    }
    $('can-rows').textContent = `${canFrames.length} frames · ${canMatrix.size} IDs`;
}

function appendCanTraceRow(f) {
    const tbody = $('can-tbody');
    const tr = document.createElement('tr');
    tr.className = f.dir === 'tx' ? 'tx' : 'rx';
    const tp = (f.extended ? 'EXT' : 'STD') + (f.rtr ? '/RTR' : '');
    tr.innerHTML =
        `<td>${fmtTs(f.ts_ms)}</td><td class="dir">${esc((f.dir || '').toUpperCase())}</td>` +
        `<td>${esc(f.source || '')}</td><td>${esc(f.id_hex)}</td><td>${tp}</td><td>${f.dlc}</td>` +
        `<td class="hex">${esc(f.data)}</td><td style="color:#7dcea0">${esc(hexToAscii(f.data))}</td>`;
    tbody.appendChild(tr);
    while (tbody.childElementCount > MAX_ROWS) tbody.firstElementChild.remove();
    $('can-wrap').scrollTop = $('can-wrap').scrollHeight;
}

function renderCanTraceFull() {
    const tbody = $('can-tbody');
    tbody.textContent = '';
    for (const f of canFrames) if (canMatchesFilter(f)) appendCanTraceRow(f);
}

function renderCanMatrix() {
    const tbody = $('can-mbody');
    const frag = document.createDocumentFragment();
    const sorted = Array.from(canMatrix.values()).sort((a, b) => parseInt(a.id_hex, 16) - parseInt(b.id_hex, 16));
    for (const m of sorted) {
        if (!canMatchesFilter(m)) continue;
        const tr = document.createElement('tr');
        const htmlBytes = m.bytes.map((b, i) => `<span class="bus-byte${m.chgMask[i] ? ' chg' : ''}">${esc(b)}</span>`).join(' ');
        tr.innerHTML =
            `<td style="color:#00d4ff;font-weight:bold">${esc(m.id_hex)}</td>` +
            `<td>${m.extended ? 'EXT' : 'STD'}${m.rtr ? '/RTR' : ''}</td>` +
            `<td>${m.count}</td><td>${m.dt !== null ? m.dt : '—'}</td><td>${m.dlc}</td>` +
            `<td>${htmlBytes}</td><td style="color:#7dcea0">${esc(hexToAscii(m.data))}</td>`;
        frag.appendChild(tr);
    }
    tbody.textContent = '';
    tbody.appendChild(frag);
}

function openCanSse() {
    if (canSse) return;
    const es = new EventSource(API + '/api/can/stream?backlog=150');
    canSse = es;
    es.addEventListener('status', ev => { try { renderCanStatus(JSON.parse(ev.data)); setCanErr(''); } catch (e) {} });
    es.addEventListener('backlog', ev => { try { const j = JSON.parse(ev.data); if (!canFrames.length && Array.isArray(j.frames)) j.frames.forEach(appendCanFrame); } catch (e) {} });
    es.addEventListener('frame', ev => { if (!canPaused) try { appendCanFrame(JSON.parse(ev.data)); } catch (e) {} });
    es.onerror = () => { if (es.readyState === EventSource.CLOSED && canSse === es) { canSse = null; canRetry = setTimeout(openCanSse, 3000); } };
}

// ── RS485 UI Actions ──────────────────────────────────────────────────────
$('bus-tab-master').onclick = () => {
    $('bus-tab-master').classList.add('on'); $('bus-tab-slave').classList.remove('on');
    $('bus-view-master').style.display = ''; $('bus-view-slave').style.display = 'none';
};
$('bus-tab-slave').onclick = () => {
    $('bus-tab-slave').classList.add('on'); $('bus-tab-master').classList.remove('on');
    $('bus-view-slave').style.display = ''; $('bus-view-master').style.display = 'none';
};
$('bus-cfg-go').onclick = async () => {
    const fmt = $('bus-fmt').value;
    try {
        renderRsStatus(await api('/api/rs485/config', {
            baud: +$('bus-baud').value, bytesize: +fmt[0], parity: fmt[1], stopbits: +fmt[2],
            inter_frame_ms: +$('bus-ifm').value,
        }));
        setRsErr('');
    } catch (e) { setRsErr(e.message); }
};
$('mb-fc').onchange = () => {
    const fc = +$('mb-fc').value;
    const isWrite = [5, 6, 15, 16].includes(fc);
    $('mb-cnt-lbl').textContent = isWrite ? 'Value(s)' : 'Count';
    if (isWrite && $('mb-arg').value === '2') $('mb-arg').value = fc === 5 ? '1' : '123';
};
$('mb-go').onclick = async () => {
    const fc = +$('mb-fc').value;
    const body = {unit: +$('mb-unit').value, fc, address: +$('mb-addr').value, timeout_ms: +$('mb-tmo').value};
    const arg = $('mb-arg').value.trim();
    if ([5, 6].includes(fc)) body.value = parseInt(arg, 0);
    else if ([15, 16].includes(fc)) body.values = arg.split(/[\s,]+/).filter(Boolean).map(x => parseInt(x, 0));
    else body.count = parseInt(arg, 0) || 1;
    const out = $('bus-master-out');
    out.className = 'bus-out'; out.textContent = 'Sending…';
    try {
        const res = await api('/api/modbus/request', body);
        const valTxt = res.values !== undefined && res.values !== null ? JSON.stringify(res.values)
            : (res.value !== undefined && res.value !== null ? String(res.value) : 'OK');
        out.textContent = `OK (${res.latency_ms} ms) · values=${valTxt}\nTX: ${res.tx_hex}\nRX: ${res.rx_hex}`;
        setRsErr('');
    } catch (e) { out.className = 'bus-out err'; out.textContent = 'ERR: ' + e.message; }
};
$('bus-raw-go').onclick = async () => {
    const hex = $('bus-raw-in').value.trim();
    if (!hex) return;
    const out = $('bus-master-out');
    out.className = 'bus-out'; out.textContent = 'Sending raw…';
    try {
        const res = await api('/api/rs485/txrx', {hex, timeout_ms: +$('mb-tmo').value});
        out.textContent = res.timed_out
            ? `TX OK, no reply (${res.latency_ms} ms)\nTX: ${res.tx_hex}`
            : `RX ${res.rx_len} B (${res.latency_ms} ms)\nTX: ${res.tx_hex}\nRX: ${res.rx_hex}`;
        setRsErr('');
    } catch (e) { out.className = 'bus-out err'; out.textContent = 'ERR: ' + e.message; }
};
$('sl-toggle').onclick = async () => {
    const en = !(rsStatus && rsStatus.slave && rsStatus.slave.enabled);
    try { renderRsStatus(await api('/api/modbus/slave', {enabled: en})); setRsErr(''); } catch (e) { setRsErr(e.message); }
};
$('sl-set').onclick = async () => {
    const uid = String(+$('sl-unit').value), bank = $('sl-bank').value, pairs = $('sl-pairs').value.trim();
    if (!pairs) return;
    const map = {};
    for (const tok of pairs.split(/[,;\n]+/)) {
        const m = tok.trim().match(/^(\S+)\s*=\s*(\S+)$/);
        if (!m) { setRsErr('Bad pair: ' + tok + ' (use addr=val)'); return; }
        map[String(parseInt(m[1], 0))] = parseInt(m[2], 0);
    }
    try { renderRsStatus(await api('/api/modbus/slave', {units: {[uid]: {[bank]: map}}, merge: true})); setRsErr(''); } catch (e) { setRsErr(e.message); }
};
$('sl-fault-go').onclick = async () => {
    try {
        renderRsStatus(await api('/api/modbus/slave', {
            fault: {delay_ms: +$('sl-delay').value, drop_next: +$('sl-drop').value, bad_crc_next: +$('sl-badcrc').value,
                    exception_code: +$('sl-exc').value, exception_next: +$('sl-excn').value},
        }));
        setRsErr('');
    } catch (e) { setRsErr(e.message); }
};
$('bus-pause').onclick = () => {
    rsPaused = !rsPaused;
    $('bus-pause').className = 'bus-btn' + (rsPaused ? ' on' : '');
    $('bus-pause').textContent = rsPaused ? '▶ Resume' : '⏸ Pause';
};
$('bus-autoscroll').onclick = () => { rsAutoScroll = !rsAutoScroll; $('bus-autoscroll').classList.toggle('on', rsAutoScroll); };
$('bus-clear').onclick = async () => {
    rsFrames = []; $('bus-tbody').innerHTML = ''; $('bus-rows').textContent = '0 frames';
    try { await api('/api/rs485/clear', {}); } catch (e) {}
};
$('bus-csv').onclick = () => {
    const rows = ['ts_ms,dir,source,unit,fc,decoded,crc_ok,latency_ms,hex'];
    for (const f of rsFrames) {
        const m = f.modbus;
        rows.push([f.ts_ms, f.dir, f.source, m ? m.unit : '', m ? m.fc : '',
            '"' + summarizeModbus(m).replace(/"/g, '""') + '"', m ? m.crc_ok : '', f.latency_ms ?? '', '"' + f.hex + '"'].join(','));
    }
    const a = document.createElement('a');
    a.href = URL.createObjectURL(new Blob([rows.join('\n') + '\n'], {type: 'text/csv;charset=utf-8'}));
    a.download = 'rs485_' + new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19) + '.csv';
    a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 2000);
};

// ── CAN UI Actions ────────────────────────────────────────────────────────
$('can-sub-tx').onclick = () => {
    $('can-sub-tx').classList.add('on'); $('can-sub-resp').classList.remove('on');
    $('can-view-tx').style.display = ''; $('can-view-resp').style.display = 'none';
};
$('can-sub-resp').onclick = () => {
    $('can-sub-resp').classList.add('on'); $('can-sub-tx').classList.remove('on');
    $('can-view-resp').style.display = ''; $('can-view-tx').style.display = 'none';
};
$('can-toggle').onclick = async () => {
    const want = !(canStatus && canStatus.up);
    try {
        renderCanStatus(await api('/api/can/config', {
            state: want ? 'up' : 'down',
            bitrate: +$('can-rate').value,
            listen_only: $('can-lo').checked,
            loopback: $('can-lb').checked,
        }));
        setCanErr('');
    } catch (e) { setCanErr(e.message); }
};
$('can-tx-go').onclick = async () => {
    try {
        await api('/api/can/send', {
            id: $('can-tx-id').value.trim(),
            data: $('can-tx-data').value.trim(),
            extended: $('can-tx-ext').checked,
            rtr: $('can-tx-rtr').checked,
        });
        setCanErr('');
    } catch (e) { setCanErr(e.message); }
};
$('can-cyc-add').onclick = async () => {
    try {
        renderCanStatus(await api('/api/can/periodic', {
            action: 'set', name: $('can-cyc-name').value.trim() || 'job1',
            id: $('can-tx-id').value.trim(), data: $('can-tx-data').value.trim(),
            extended: $('can-tx-ext').checked, rtr: $('can-tx-rtr').checked,
            period_ms: +$('can-cyc-ms').value,
        }));
        setCanErr('');
    } catch (e) { setCanErr(e.message); }
};
$('can-cyc-clr').onclick = async () => {
    try { renderCanStatus(await api('/api/can/periodic', {action: 'clear'})); setCanErr(''); } catch (e) { setCanErr(e.message); }
};
$('can-r-add').onclick = async () => {
    try {
        renderCanStatus(await api('/api/can/responder', {
            action: 'set',
            rule: {
                name: $('can-r-name').value.trim() || 'rule1',
                match_id: $('can-r-mid').value.trim(),
                match_data_prefix: $('can-r-mpref').value.trim(),
                reply_id: $('can-r-rid').value.trim(),
                reply_data: $('can-r-rdata').value.trim(),
                delay_ms: +$('can-r-delay').value,
                drop_next: +$('can-r-drop').value,
            },
        }));
        setCanErr('');
    } catch (e) { setCanErr(e.message); }
};
$('can-r-clr').onclick = async () => {
    try { renderCanStatus(await api('/api/can/responder', {action: 'clear'})); setCanErr(''); } catch (e) { setCanErr(e.message); }
};
$('can-mode-trace').onclick = () => {
    canView = 'trace';
    $('can-mode-trace').classList.add('on'); $('can-mode-matrix').classList.remove('on');
    $('can-tbl-trace').style.display = ''; $('can-tbl-matrix').style.display = 'none';
    renderCanTraceFull();
};
$('can-mode-matrix').onclick = () => {
    canView = 'matrix';
    $('can-mode-matrix').classList.add('on'); $('can-mode-trace').classList.remove('on');
    $('can-tbl-matrix').style.display = ''; $('can-tbl-trace').style.display = 'none';
    renderCanMatrix();
};
$('can-filter').oninput = () => { if (canView === 'trace') renderCanTraceFull(); else renderCanMatrix(); };
$('can-pause').onclick = () => {
    canPaused = !canPaused;
    $('can-pause').className = 'bus-btn' + (canPaused ? ' on' : '');
    $('can-pause').textContent = canPaused ? '▶ Resume' : '⏸ Pause';
};
$('can-clear').onclick = async () => {
    canFrames = []; canMatrix.clear();
    $('can-tbody').textContent = ''; $('can-mbody').textContent = '';
    $('can-rows').textContent = '0 frames';
    try { await api('/api/can/clear', {}); } catch (e) {}
};
$('can-csv').onclick = () => {
    const rows = ['ts_ms,dir,source,id,extended,rtr,dlc,data'];
    for (const f of canFrames) rows.push([f.ts_ms, f.dir, f.source, f.id_hex, f.extended, f.rtr, f.dlc, '"' + f.data + '"'].join(','));
    const a = document.createElement('a');
    a.href = URL.createObjectURL(new Blob([rows.join('\n') + '\n'], {type: 'text/csv;charset=utf-8'}));
    a.download = 'can_' + new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19) + '.csv';
    a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 2000);
};

// ── Slot card decoration for the multi-interface USB bus adapter ──────────
function adapterSlotHtml(s) {
    const st = rsStatus || {};
    const cs = canStatus || {};
    const p = st.adapter_ports || {};
    const c = st.counters || {};
    const row = (k, v, d) => '<div><span class="k">' + k + ':</span> <span>' + v + '</span>' +
        (d ? ' <span class="d">' + d + '</span>' : '') + '</div>';
    const devs = (s.usb_devices || []).map(d => esc(d.vid_pid) + ' ' + esc(d.product || '')).join(' · ');
    const fmt = st.baud ? `${st.baud} ${st.bytesize || 8}${st.parity || 'N'}${st.stopbits || 1}` : '—';
    const canInfo = cs.up
        ? `${cs.bus_state} · ${cs.bitrate >= 1000000 ? (cs.bitrate / 1000000) + 'M' : (cs.bitrate / 1000) + 'k'}`
        : (cs.backend ? `${cs.backend} (DOWN)` : 'CAN 2.0A/B');
    return '<div class="h">Device</div>' +
        row('Instrument', 'Isolated Multi-Bus Adapter', 'Ollie V2') +
        row('Isolation', 'Galvanic from host', 'shared GND_ISO across ports') +
        '<div class="h">Interfaces</div>' +
        row('RS485', esc(p.rs485 ? '/dev/MEATPI-RS485 → ' + p.rs485 : (st.device || '—')), 'auto-dir · ' + fmt) +
        row('CAN', esc(p.can0 ? '/dev/MEATPI-CAN0 → ' + p.can0 : (cs.device || '—')), esc(canInfo)) +
        row('RS232', esc(p.rs232 ? '/dev/MEATPI-RS232 → ' + p.rs232 : '—')) +
        row('UARTA / B', esc((p.uarta || '—') + ' / ' + (p.uartb || '—')), 'isolated + RTS/CTS/DTR') +
        '<div class="h">USB</div>' +
        row('Devices', devs || '—') +
        row('RFC2217', s.tcp_port || '-', 'unused — excluded from DUT slots') +
        '<div class="h">Service</div>' +
        row('hil-instruments', ':8081 · ' + esc(st.mode || 'idle'),
            `RS485 ${c.tx_frames || 0}/${c.rx_frames || 0} · CAN ${(cs.counters || {}).tx_frames || 0}/${(cs.counters || {}).rx_frames || 0}`);
}

function decorateSlots(slots) {
    const box = document.getElementById('slots');
    if (!box || !slots) return;
    slots.forEach((s, k) => {
        const card = box.children[k];
        if (!card) return;
        const devs = s.usb_devices || [];
        const match = devs.some(d => ADAPTER_VIDPIDS.has((d.vid_pid || '').toLowerCase()));
        if (!match) return;
        card.classList.remove('absent');
        card.classList.add('bus-slot');
        const pill = card.querySelector('.status');
        const active = !!((rsStatus && rsStatus.slave && rsStatus.slave.enabled) || (canStatus && canStatus.up));
        if (pill) {
            pill.className = 'status ' + (active ? 'bus-active' : 'bus-instr');
            pill.textContent = (canStatus && canStatus.up) ? 'CAN UP' : ((rsStatus && rsStatus.slave && rsStatus.slave.enabled) ? 'MODBUS SLAVE' : 'BUS ADAPTER');
        }
        const info = card.querySelector('.slot-info');
        if (info) { info.classList.add('bus-sinfo'); info.innerHTML = adapterSlotHtml(s); }
        const url = card.querySelector('.url-box');
        if (url) {
            url.className = 'url-box bus-open';
            url.textContent = '▸ Open the Fieldbus (RS485 / CAN) card';
            url.onclick = () => {
                if (mount.style.display === 'none') {
                    const chip = [...document.querySelectorAll('.dash-chip')].find(c => /Fieldbus|RS485|Bus/i.test(c.textContent));
                    if (chip) chip.click();
                }
                mount.scrollIntoView({behavior: 'smooth', block: 'start'});
            };
            let auxRow = card.querySelector('.bus-aux-links');
            if (auxRow) auxRow.remove();
            auxRow = document.createElement('div');
            auxRow.className = 'bus-aux-links';
            auxRow.style.cssText = 'display:flex;gap:6px;margin-top:6px;flex-wrap:wrap;';
            ['UARTA', 'UARTB', 'RS232'].forEach(pn => {
                const b = document.createElement('button');
                b.type = 'button';
                b.className = 'bus-btn';
                b.style.cssText = 'flex:1;padding:4px 6px;font-size:0.78em;';
                b.textContent = '▸ ' + pn;
                b.title = 'Open Serial Monitor on AUX:' + pn;
                b.onclick = () => {
                    if (typeof window.openSerialMonitorSlot === 'function') {
                        window.openSerialMonitorSlot('AUX:' + pn);
                    }
                };
                auxRow.appendChild(b);
            });
            url.after(auxRow);
        }
    });
}

(function hookRenderSlots() {
    const orig = window.renderSlots;
    if (typeof orig !== 'function' || orig._bus) return;
    const w = function (slots) { orig.apply(this, arguments); lastSlots = slots; decorateSlots(slots); };
    w._bus = true;
    if (orig._dut) w._dut = true;
    if (orig._la) w._la = true;
    if (orig._ser) w._ser = true;
    window.renderSlots = w;
})();

mount.addEventListener('dash-panel-visibility', e => {
    visible = !!e.detail.visible;
    syncStreams();
});
window.addEventListener('beforeunload', () => { closeRsSse(); closeCanSse(); });

fetch('/api/devices').then(r => r.json()).then(j => { if (j.slots) { lastSlots = j.slots; decorateSlots(j.slots); } }).catch(() => {});
api('/api/can/status').then(renderCanStatus).catch(() => {});
syncStreams();
})();
