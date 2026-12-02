#!/usr/bin/env python3
"""MCP server for the HIL instruments service — zero dependencies.

Companion to testbench_mcp.py (left untouched). Thin stdio proxy:
  * meter_*, dac_*, io_*, logic_* -> instruments service (INSTRUMENTS_URL, default :8081)
  * dut_console   -> one console command on a DUT through the portal's serial
                     API (TESTBENCH_URL), returning the OK/ERR reply line.

Run: TESTBENCH_URL=http://<bench>:8080 INSTRUMENTS_URL=http://<bench>:8081 \
     DUT_SLOT=<slot label> python3 instruments_mcp.py
DUT_SLOT (optional): slot used by dut_console / dut_probe when none is given.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PORTAL = os.environ.get("TESTBENCH_URL", "http://localhost:8080").rstrip("/")
INSTR = os.environ.get("INSTRUMENTS_URL", "").rstrip("/") or \
    PORTAL.rsplit(":", 1)[0] + ":8081"
DUT_SLOT = os.environ.get("DUT_SLOT", "").strip()

S_INT = {"type": "integer"}
S_NUM = {"type": "number"}
S_STR = {"type": "string"}

TRIGGER_PROPS = {
    "trigger": dict(**S_STR, description="wait for a condition before keeping data: 'CH1=r' "
                    "(r rising, f falling, e any edge, 0/1 level), comma = AND, e.g. 'CH1=r,CH2=0' "
                    "(one edge at most). With a trigger, duration_ms is the window AFTER it."),
    "pre_ms": dict(**S_INT, default=100, description="window kept before the trigger"),
    "timeout_ms": dict(**S_INT, default=10000, minimum=1, maximum=60000,
                       description="how long to wait for the trigger; if it never comes the "
                                   "result has triggered=false (not an error)"),
    "cycles": dict(**S_INT, description="list up to N cycles per channel as [t_rise_s, high_s, "
                                        "period_s, duty_pct] (time-proportional / slow PWM check)"),
}

SPECS = [
    dict(name="instruments_info", method="GET", path="/api/info",
         desc="HIL instruments service version and which instruments are present."),
    dict(name="meter_read", method="POST", path="/api/meter/read",
         desc="Bench voltmeter: measure DC volts at its input, averaged over `samples` fresh "
              "conversions. Default backend U087 (isolated, differential V+/V-, +/-32 V at pga 1, "
              "+/-16 V at pga 2, max 36 V; ~31 ms per sample at 32 sps); the legacy ADS1110 "
              "backend is single-ended vs bench GND, 0..~12 V. Returns calibrated `volts`, raw "
              "codes and `ol` (over range). meter_status says which backend is active.",
         props={"samples": dict(**S_INT, default=8, minimum=1, maximum=256)}, timeout=60),
    dict(name="meter_config", method="POST", path="/api/meter/config",
         desc="Voltmeter data rate / gain. Valid values depend on the backend (meter_status "
              "lists `rates` and `ranges`): U087 sps 8..860 (default 32), pga 1 (+/-32 V) or "
              "2 (+/-16 V). autorange=true lets the live stream (dashboard multimeter) pick the "
              "pga; an explicit pga turns autorange off.",
         props={"sps": S_INT, "pga": S_INT, "autorange": {"type": "boolean"}}),
    dict(name="meter_status", method="GET", path="/api/meter/status",
         desc="Voltmeter model, address, isolated, sps, pga, rates, ranges, autorange and "
              "calibration (factory factor from the unit EEPROM, user gain/offset)."),
    dict(name="dac_status", method="GET", path="/api/dac/status",
         desc="Bench DAC (DAC2 / GP8413, 2 outputs DAC0/DAC1 vs AGND, 0..10 V, 2.44 mV steps): "
              "commanded volts and codes, per-channel calibration, max_v ceiling. The DAC is "
              "write-only: volts are what was commanded, measure with meter_read to verify."),
    dict(name="dac_set", method="POST", path="/api/dac/set",
         desc="Set a bench DAC output: channel 0|1 and volts (0..10, or 0..max_v if the bench "
              "config limits it). Or volts=[v0, v1] for both at once. The service starts with "
              "both outputs at 0 V; put them back to 0 V (dac_off) when done.",
         props={"channel": dict(**S_INT, enum=[0, 1], default=0),
                "volts": {"description": "number, or [v0, v1]"}},
         required=["volts"]),
    dict(name="dac_off", method="POST", path="/api/dac/off",
         desc="Both bench DAC outputs to 0 V."),
    dict(name="io_status", method="GET", path="/api/io/status",
         desc="Bench digital I/O unit (8 channels IO0..IO7, 3.3 V logic): mode of each channel "
              "(DI, DO, PWM, ADC), DO levels, PWM duty, and how many unit resets (configuration "
              "lost and re-applied) the service has seen."),
    dict(name="io_read", method="GET", path="/api/io/read",
         desc="Level of every bench I/O channel now: DI read from the unit (an open input reads "
              "1), DO/PWM as commanded, ADC in counts and volts "
              "(0..3.3 V). ~15 ms per call; t_epoch_ms on the Pi clock. For timing (edges, "
              "pulse width, PWM duty) wire the channel to the logic analyzer instead.",
         timeout=15),
    dict(name="io_mode", method="POST", path="/api/io/mode",
         desc="Configure one bench I/O channel: mode DI, DO (with initial level, default 0), "
              "PWM or ADC. A DO drives the pin: make sure the channel is wired as an output "
              "(on a bench panel with direction switches, that switch must be OUT).",
         props={"channel": dict(**S_STR, description="IO0..IO7 or 0..7"),
                "mode": dict(**S_STR, enum=["DI", "DO", "PWM", "ADC"]),
                "level": dict(**S_INT, enum=[0, 1], default=0)},
         required=["channel", "mode"]),
    dict(name="io_write", method="POST", path="/api/io/write",
         desc="Set bench I/O channels that are in DO mode to 0 or 1: one channel "
              "(channel + level) or several at once with levels={'IO0': 1, 'IO1': 0}, written in "
              "one I2C transfer so they change together (<1 ms apart; separate calls are "
              "10-30 ms apart). `atomic` false = a non-DO channel sat between them.",
         props={"channel": dict(**S_STR, description="IO0..IO7 or 0..7"),
                "level": dict(**S_INT, enum=[0, 1]),
                "levels": {"type": "object", "description": "e.g. {'IO0': 1, 'IO1': 0}"}}),
    dict(name="io_pwm", method="POST", path="/api/io/pwm",
         desc="PWM on a bench I/O channel (sets mode PWM): duty 0..100 % in 1 % steps, fixed "
              "~1 kHz (unit oscillator: measure the real frequency with the logic analyzer).",
         props={"channel": dict(**S_STR, description="IO0..IO7 or 0..7"),
                "duty_pct": dict(**S_INT, minimum=0, maximum=100)},
         required=["channel", "duty_pct"]),
    dict(name="logic_status", method="GET", path="/api/logic/status",
         desc="Logic analyzer (Saleae Logic clone, sigrok fx2lafw) on the Pi: present, busy, "
              "channels (probe CH1..CH8 = D0..D7, labels), supported samplerates."),
    dict(name="logic_capture", method="POST", path="/api/logic/capture",
         desc="Capture digital signals (blocking) and return per channel: edges [[t_s, new_level], ...] "
              "(t from first sample), frequency_hz, duty_pct, period/high/low stats, or "
              "static level. t0_epoch_ms = first sample on the Pi clock (aligns with meter "
              "stream timestamps, few ms). Pi 3: up to 12 MHz reliable (16 MHz may overrun); "
              "samples = rate*duration <= 200M. 3.3 V logic, common GND with the DUT. "
              "With `trigger`: returns triggered, trigger.{trigger_s, after_arm_s, trigger_epoch_ms, "
              "levels, levels_before} (all 8 channels at the trigger sample). To catch an event "
              "you cause yourself (console command), use logic_arm + logic_result instead.",
         props={"samplerate": dict(**S_STR, default="1m",
                                   description="e.g. '100k', '1m', '12m' (or Hz as integer)"),
                "duration_ms": dict(**S_INT, default=1000, minimum=1, maximum=60000),
                "channels": {"type": "array", "items": S_STR,
                             "description": "e.g. ['CH1'] or ['D0','D1']; default all 8"},
                "labels": {"type": "object", "description": "e.g. {'D0': 'LED'}"},
                "max_edges": dict(**S_INT, default=200,
                                  description="edges listed per channel (stats use all)"),
                **TRIGGER_PROPS},
         timeout=200),
    dict(name="logic_arm", method="POST", path="/api/logic/arm",
         desc="Start a capture (same arguments as logic_capture, usually with a trigger) and "
              "return as soon as the analyzer is sampling (armed, capture_id). Then stimulate the "
              "DUT (a console command, a button...) and call logic_result: nothing that happens "
              "after the arm is missed. Typical: logic_arm trigger='CH1=r' timeout_ms=5000 -> "
              "dut_console -> logic_result.",
         props={"samplerate": dict(**S_STR, default="1m"),
                "duration_ms": dict(**S_INT, default=1000, minimum=1, maximum=60000),
                "channels": {"type": "array", "items": S_STR},
                "labels": {"type": "object"},
                "max_edges": dict(**S_INT, default=200), **TRIGGER_PROPS},
         timeout=60),
    dict(name="logic_result", method="GET", path="/api/logic/result",
         desc="Result of an armed capture (logic_arm), same shape as logic_capture. Waits up to "
              "wait_s; if still running returns done=false (call again).",
         props={"id": dict(**S_INT, description="capture_id from logic_arm (default: latest)"),
                "wait_s": dict(**S_NUM, default=30, maximum=120)},
         timeout=150),
    dict(name="logic_state", method="GET", path="/api/logic/state",
         desc="Is each GPIO high or low right now? Short capture (~0.1 s total) -> per channel "
              "level, stable (no edge in the window), and frequency/duty if it is toggling. "
              "For a slow output (time-proportional, blink) make window_ms longer than its period.",
         props={"channels": {"type": "array", "items": S_STR, "description": "default all 8"},
                "window_ms": dict(**S_INT, default=20, minimum=1, maximum=60000)},
         timeout=90),
    dict(name="dut_info", method="GET", path="/api/dut/status",
         desc="ESP32 DUTs on the bench USB (sysfs, no traffic to the device): VID:PID, product, "
              "serial (= MAC on native USB-Serial/JTAG), speed, port, interfaces/tty; plus the "
              "cached result of the last dut_probe per device (chip, flash, partitions, firmware)."),
    dict(name="dut_probe", method="POST", path="/api/dut/probe",
         desc="Read a DUT's identity from its ROM bootloader (esptool, one session): chip model/"
              "revision/features, crystal, MAC, flash JEDEC id and size, partition table and the "
              "esp_app_desc of every app partition (project, version, IDF, ELF SHA-256). "
              "REBOOTS the DUT (outputs back to their power-on state); the serial proxy is restored.",
         props={"slot": dict(**S_STR, description="slot label; default $DUT_SLOT")}, timeout=120),
    dict(name="dut_console", method="CONSOLE", path="/api/serial/write",
         desc="Send one line to a DUT console (e.g. 'info') and return "
              "the first reply line starting with OK/ERR (or with `expect` if given).",
         props={"slot": dict(**S_STR, description="slot label; default $DUT_SLOT"), "command": S_STR,
                "expect": dict(**S_STR, description="reply prefix to wait for, e.g. 'OK dac'"),
                "timeout": dict(**S_NUM, default=5)},
         required=["command"]),
    dict(name="rs485_status", method="GET", path="/api/rs485/status",
         desc="Isolated bench RS485 / Modbus RTU interface status: device presence, serial config "
              "(baud/parity/stopbits/inter_frame_ms), active mode (idle/sniffer/slave), virtual "
              "slave register map, fault injection state, and frame/CRC/timeout counters."),
    dict(name="rs485_config", method="POST", path="/api/rs485/config",
         desc="Configure bench RS485 serial parameters: baud (300..500000), parity (N|E|O), "
              "stopbits (1|2), bytesize (7|8), and inter_frame_ms pause between transactions "
              "(default 20 ms). Physical termination/bias switches are manual on the adapter.",
         props={"baud": dict(**S_INT, minimum=300, maximum=500000),
                "parity": dict(**S_STR, enum=["N", "E", "O"]),
                "stopbits": dict(**S_INT, enum=[1, 2]),
                "bytesize": dict(**S_INT, enum=[7, 8]),
                "inter_frame_ms": dict(**S_NUM, minimum=0, maximum=5000)}),
    dict(name="rs485_txrx", method="POST", path="/api/rs485/txrx",
         desc="Send raw hex bytes (or UTF-8 text) on the isolated RS485 bus and read back the "
              "framed reply (auto-direction hardware transceiver). Returns tx_hex, rx_hex, "
              "latency_ms, timed_out, and best-effort Modbus RTU decode.",
         props={"hex": dict(**S_STR, description="hex bytes, e.g. '01 03 00 00 00 02 C4 0B'"),
                "text": dict(**S_STR, description="UTF-8 text alternative to hex"),
                "timeout_ms": dict(**S_NUM, default=500, minimum=0, maximum=15000),
                "silent_ms": dict(**S_NUM, description="inter-frame silence gap in ms (auto if omitted)")},
         timeout=20),
    dict(name="modbus_request", method="POST", path="/api/modbus/request",
         desc="Modbus RTU Master request over isolated RS485 (when the DUT is a Modbus slave). "
              "Supports FC 1/2 (read coils/discrete), 3/4 (read holding/input regs), 5/6 (write "
              "single coil/reg), 15/16 (write multiple coils/regs). Handles CRC-16, exception "
              "decoding, and latency measurement.",
         props={"unit": dict(**S_INT, minimum=0, maximum=247, default=1),
                "fc": dict(**S_INT, enum=[1, 2, 3, 4, 5, 6, 15, 16], default=3),
                "address": dict(**S_INT, minimum=0, maximum=65535, default=0),
                "count": dict(**S_INT, minimum=1, maximum=2000, default=1),
                "value": dict(**S_INT, description="single value for FC5 (0|1) or FC6 (0..65535)"),
                "values": {"type": "array", "items": S_INT,
                           "description": "list of values for FC15 (0|1) or FC16 (0..65535)"},
                "timeout_ms": dict(**S_NUM, default=500, minimum=10, maximum=15000)},
         required=["unit", "fc", "address"], timeout=20),
    dict(name="modbus_slave", method="POST", path="/api/modbus/slave",
         desc="Configure or toggle the virtual Modbus RTU Slave simulator on the bench RS485 port "
              "(when the DUT is a Modbus master). Define per-unit register banks (holding, input, "
              "coils, discrete) and optional fault injection (delay_ms, drop_next, bad_crc_next, "
              "exception_code, exception_next) to test DUT retries and error handling.",
         props={"enabled": {"type": "boolean"},
                "merge": {"type": "boolean", "default": True,
                          "description": "true merges into existing unit maps; false replaces"},
                "units": {"type": "object",
                          "description": "e.g. {'1': {'holding': {'0': 100, '1': 250}, 'coils': {'0': 1}}}"},
                "fault": {"type": "object",
                          "description": "e.g. {'delay_ms': 0, 'drop_next': 0, 'bad_crc_next': 0, 'exception_code': 0, 'exception_next': 0}"}}),
    dict(name="can_status", method="GET", path="/api/can/status",
         desc="Isolated bench CAN 2.0A/B interface status: presence, backend (socketcan gs_usb or "
              "direct slcan), up/down, bus_state, bitrate, error flags, counters, active periodic "
              "TX jobs and virtual ECU responder rules."),
    dict(name="can_config", method="POST", path="/api/can/config",
         desc="Bring bench CAN 2.0A/B UP or DOWN and set bitrate (10k..1M, default 500000), "
              "listen_only (passive sniff without ACK), or loopback (SocketCAN gs_usb only). "
              "Physical 120 ohm termination switch is manual on the adapter.",
         props={"state": dict(**S_STR, enum=["up", "down"]),
                "bitrate": dict(**S_INT, enum=[10000, 20000, 50000, 100000, 125000, 250000, 500000, 800000, 1000000]),
                "listen_only": {"type": "boolean"},
                "loopback": {"type": "boolean"},
                "restart_ms": dict(**S_INT, default=100)}),
    dict(name="can_send", method="POST", path="/api/can/send",
         desc="Send one CAN 2.0A/B frame (id + hex data up to 8 bytes, extended/rtr flags) or a "
              "list of frames with optional delay_ms between them.",
         props={"id": dict(**S_STR, description="hex or int arbitration ID, e.g. '0x123'"),
                "data": dict(**S_STR, description="hex payload up to 8 bytes, e.g. '11 22 33 44'"),
                "extended": {"type": "boolean", "default": False},
                "rtr": {"type": "boolean", "default": False},
                "frames": {"type": "array", "items": {"type": "object"},
                           "description": "optional batch of {id, data, extended, rtr, delay_ms}"}}),
    dict(name="can_periodic", method="POST", path="/api/can/periodic",
         desc="Start, stop, or clear cyclic CAN TX jobs running directly on the bench Pi (e.g. "
              "ECU heartbeat, BMS frames, vehicle speed/RPM every 20..1000 ms).",
         props={"action": dict(**S_STR, enum=["set", "stop", "clear"], default="set"),
                "name": dict(**S_STR, description="job name, e.g. 'ecu_hb'"),
                "id": dict(**S_STR, description="arbitration ID, e.g. '0x100'"),
                "data": dict(**S_STR, description="hex payload up to 8 bytes"),
                "extended": {"type": "boolean", "default": False},
                "period_ms": dict(**S_NUM, minimum=10, maximum=60000, default=100),
                "count": dict(**S_INT, minimum=0, default=0, description="0 = infinite")}),
    dict(name="can_request", method="POST", path="/api/can/request",
         desc="Send one CAN frame and wait for the first matching reply frame (OBD-II PID, UDS, "
              "CANopen SDO). Returns tx frame, reply frame, and latency_ms.",
         props={"id": dict(**S_STR, description="request ID, e.g. '0x7DF'"),
                "data": dict(**S_STR, description="hex payload, e.g. '02 01 0C 00 00 00 00 00'"),
                "extended": {"type": "boolean", "default": False},
                "reply_id": dict(**S_STR, description="expected reply ID, e.g. '0x7E8'"),
                "reply_mask": dict(**S_STR, description="optional ID bitmask"),
                "reply_prefix": dict(**S_STR, description="optional reply data prefix hex, e.g. '04 41 0C'"),
                "timeout_ms": dict(**S_NUM, default=1000, minimum=10, maximum=15000)},
         required=["id"], timeout=20),
    dict(name="can_responder", method="POST", path="/api/can/responder",
         desc="Manage deterministic Virtual ECU / OBD-II auto-reply rules on the bench Pi with "
              "optional fault injection (delay_ms, drop_next). Replies in <2 ms when the DUT "
              "transmits a matching CAN frame.",
         props={"action": dict(**S_STR, enum=["set", "delete", "clear", "enable", "disable"], default="set"),
                "name": dict(**S_STR, description="rule name for delete/enable/disable"),
                "rule": {"type": "object",
                         "description": "{name, match_id, match_mask?, match_data_prefix?, reply_id, reply_data, delay_ms?, drop_next?}"},
                "rules": {"type": "array", "items": {"type": "object"}}}),
    dict(name="can_capture", method="POST", path="/api/can/capture",
         desc="Capture CAN frames for duration_ms (optionally filtered by filter_id/filter_mask "
              "and/or waiting for trigger_id first). Returns Pi-clock t_epoch_ms timestamps.",
         props={"duration_ms": dict(**S_NUM, default=1000, minimum=10, maximum=30000),
                "max_frames": dict(**S_INT, default=500, minimum=1, maximum=5000),
                "filter_id": dict(**S_STR), "filter_mask": dict(**S_STR),
                "trigger_id": dict(**S_STR),
                "timeout_ms": dict(**S_NUM, default=5000, minimum=10, maximum=30000)},
         timeout=45),
    dict(name="aux_serial_status", method="GET", path="/api/auxserial/status",
         desc="Status of isolated auxiliary serial ports (UARTA, UARTB, RS232): presence, "
              "open state, baud/parity/stopbits, flow control, DTR/RTS and byte counters.",
         props={"port": dict(**S_STR, enum=["UARTA", "UARTB", "RS232"],
                             description="optional single port; omit for all ports")}),
    dict(name="aux_serial_config", method="POST", path="/api/auxserial/config",
         desc="Open/close or reconfigure an isolated auxiliary serial port (UARTA, UARTB, RS232). "
              "UARTA/UARTB support hardware RTS/CTS and manual DTR/RTS; RS232 is TX/RX only.",
         props={"port": dict(**S_STR, enum=["UARTA", "UARTB", "RS232"]),
                "open": {"type": "boolean", "description": "true to open, false to close"},
                "baud": dict(**S_INT, minimum=300, maximum=6000000),
                "parity": dict(**S_STR, enum=["N", "E", "O"]),
                "stopbits": dict(**S_INT, enum=[1, 2]),
                "rtscts": {"type": "boolean"},
                "dtr": {"type": "boolean"},
                "rts": {"type": "boolean"}},
         required=["port"]),
    dict(name="aux_serial_write", method="POST", path="/api/auxserial/write",
         desc="Send raw text or hex bytes on an isolated auxiliary serial port (UARTA, UARTB, RS232). "
              "Auto-opens the port if closed.",
         props={"port": dict(**S_STR, enum=["UARTA", "UARTB", "RS232"]),
                "text": dict(**S_STR), "hex": dict(**S_STR),
                "newline": {"type": "boolean", "default": False}},
         required=["port"]),
    dict(name="aux_serial_txrx", method="POST", path="/api/auxserial/txrx",
         desc="Send text/hex on an isolated auxiliary serial port and collect the reply until "
              "'expect' matches (substring or regex) or the line stays quiet for idle_ms.",
         props={"port": dict(**S_STR, enum=["UARTA", "UARTB", "RS232"]),
                "text": dict(**S_STR), "hex": dict(**S_STR),
                "newline": {"type": "boolean", "default": False},
                "expect": dict(**S_STR, description="substring or regex to wait for"),
                "regex": {"type": "boolean", "default": False},
                "timeout_ms": dict(**S_INT, default=1000, minimum=50, maximum=30000),
                "idle_ms": dict(**S_INT, default=50, minimum=10, maximum=5000)},
         required=["port"], timeout=35),
]
SPEC_BY_NAME = {s["name"]: s for s in SPECS}


def _req(url, method="GET", body=None, timeout=30):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read())
        except ValueError:
            return {"ok": False, "error": f"HTTP {e.code}"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def _serial_lines(slot, since):
    q = urllib.parse.urlencode({"slot": slot, "lines": 200, "since": since})
    return _req(f"{PORTAL}/api/serial/output?{q}").get("lines") or []


def dut_console(slot="", command="", expect=None, timeout=5):
    tail = _serial_lines(slot, 0)
    since = tail[-1]["ts"] if tail else 0
    w = _req(f"{PORTAL}/api/serial/write", "POST", {"slot": slot, "text": command})
    if not w.get("ok"):
        return {"ok": False, "error": "serial write failed", "detail": w}
    prefixes = (expect,) if expect else ("OK", "ERR")
    deadline = time.time() + float(timeout)
    while time.time() < deadline:
        for ln in _serial_lines(slot, since):
            if ln["ts"] <= since:
                continue
            text = ln.get("text", "")
            if text.startswith(prefixes):
                return {"ok": text.startswith("OK"), "reply": text, "ts": ln["ts"]}
        time.sleep(0.2)
    return {"ok": False, "error": f"no reply to '{command}' within {timeout}s"}


def _call(spec, args):
    args = {k: v for k, v in args.items() if v is not None}
    if spec["name"] in ("dut_console", "dut_probe"):
        args.setdefault("slot", DUT_SLOT)
        if not args["slot"]:
            return {"ok": False, "error": "slot required (or set DUT_SLOT for the MCP server)"}
    if spec["method"] == "CONSOLE":
        return dut_console(**args)
    if spec["name"] in ("logic_capture", "logic_arm", "logic_state"):
        args.setdefault("client", "mcp")   # the dashboard card shows who captured
    url = INSTR + spec["path"]
    if spec["method"] == "GET":
        if args:
            q = {k: ",".join(v) if isinstance(v, list) else v for k, v in args.items()}
            url += "?" + urllib.parse.urlencode(q)
        return _req(url, timeout=spec.get("timeout", 30))
    return _req(url, "POST", args, timeout=spec.get("timeout", 30))


class _RpcError(Exception):
    def __init__(self, code, message):
        self.code, self.message = code, message


def _tool_defs():
    return [{"name": s["name"], "description": s["desc"],
             "inputSchema": {"type": "object", "properties": s.get("props", {}),
                             "required": s.get("required", [])}}
            for s in SPECS]


def _handle(req):
    m = req.get("method")
    if m == "initialize":
        pv = (req.get("params") or {}).get("protocolVersion") or "2025-06-18"
        return {"protocolVersion": pv, "capabilities": {"tools": {}},
                "serverInfo": {"name": "hil-instruments", "version": "0.5.0"}}
    if m == "tools/list":
        return {"tools": _tool_defs()}
    if m == "tools/call":
        params = req.get("params") or {}
        spec = SPEC_BY_NAME.get(params.get("name"))
        if not spec:
            return {"content": [{"type": "text", "text": json.dumps(
                {"error": "unknown tool " + str(params.get("name")) })}], "isError": True}
        result = _call(spec, params.get("arguments") or {})
        return {"content": [{"type": "text", "text": json.dumps(result, indent=2, default=str)}]}
    if m == "ping":
        return {}
    raise _RpcError(-32601, "method not found: " + str(m))


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            continue
        if req.get("id") is None:
            continue
        try:
            resp = {"jsonrpc": "2.0", "id": req["id"], "result": _handle(req)}
        except _RpcError as e:
            resp = {"jsonrpc": "2.0", "id": req["id"],
                    "error": {"code": e.code, "message": e.message}}
        except Exception as e:  # noqa: BLE001
            resp = {"jsonrpc": "2.0", "id": req["id"],
                    "error": {"code": -32000, "message": "%s: %s" % (type(e).__name__, e)}}
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
