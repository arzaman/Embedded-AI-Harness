#!/usr/bin/env python3
"""Isolated auxiliary serial ports (UARTA, UARTB, RS232) for hil-instruments.

Manages optional multi-port isolated USB-UART/RS232 adapters (e.g. CH344Q-based
adapters exposing /dev/MEATPI-UARTA, /dev/MEATPI-UARTB, /dev/MEATPI-RS232)
without interfering with RFC2217 DUT slots.

Single-owner design: each port is owned by this service so the dashboard Serial
Monitor (SSE) and automated tests / MCP tools (`write`, `txrx`) share the live
RX stream cleanly without port contention.
"""
import base64
import collections
import json
import os
import queue
import re
import threading
import time

try:
    import serial  # pyserial
except ImportError:  # pragma: no cover
    serial = None


DEFAULT_PORTS = {
    "UARTA": {
        "symlink": "/dev/MEATPI-UARTA",
        "label": "Isolated UART A",
        "hw_flow": True,
        "max_baud": 6_000_000,
        "note": "Logic level VDDX set by SW1 (shared with UARTB)",
    },
    "UARTB": {
        "symlink": "/dev/MEATPI-UARTB",
        "label": "Isolated UART B",
        "hw_flow": True,
        "max_baud": 6_000_000,
        "note": "Logic level VDDX set by SW1 (shared with UARTA)",
    },
    "RS232": {
        "symlink": "/dev/MEATPI-RS232",
        "label": "Isolated RS232",
        "hw_flow": False,
        "max_baud": 235_000,
        "note": "TX/RX/GND only (no hardware flow control)",
    },
}

VALID_BAUDS = (
    1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200,
    230400, 460800, 921600, 1_000_000, 2_000_000, 3_000_000,
)
PARITY_MAP = {"N": "N", "E": "E", "O": "O"}
BACKLOG_LINES = 500
KEEPALIVE_S = 15.0


class AuxSerialError(Exception):
    """Raised on invalid port config, absent hardware, or I/O error."""


def _parse_hex(s: str) -> bytes:
    cleaned = re.sub(r"0x", "", str(s), flags=re.I)
    cleaned = re.sub(r"[\s,:-]+", "", cleaned)
    if not cleaned:
        return b""
    if len(cleaned) % 2 != 0 or not re.fullmatch(r"[0-9a-fA-F]+", cleaned):
        raise AuxSerialError(f"invalid hex payload: {s!r}")
    return bytes.fromhex(cleaned)


class _Subscriber:
    def __init__(self, ports: set[str]):
        self.ports = set(ports)
        self.q: queue.Queue = queue.Queue(maxsize=512)
        self.closed = False

    def push(self, event: str, payload: dict) -> None:
        if self.closed:
            return
        try:
            self.q.put_nowait((event, payload))
        except queue.Full:
            try:
                self.q.get_nowait()
            except queue.Empty:
                pass
            try:
                self.q.put_nowait((event, payload))
            except queue.Full:
                pass


class _AuxPort:
    def __init__(self, name: str, spec: dict, hub: "AuxSerialHub",
                 serial_factory=None):
        self.name = name
        self.symlink = spec["symlink"]
        self.label = spec.get("label", name)
        self.hw_flow = bool(spec.get("hw_flow", False))
        self.max_baud = int(spec.get("max_baud", 1_000_000))
        self.note = spec.get("note", "")
        self._hub = hub
        self._serial_factory = serial_factory

        self._lock = threading.Lock()
        self._tx_lock = threading.Lock()
        self._ser = None
        self.is_open = False
        self.device: str | None = None
        self.last_error: str | None = None

        self.baud = 115200
        self.parity = "N"
        self.stopbits = 1
        self.rtscts = False
        self.dtr = False
        self.rts = False

        self.counters = {"tx_bytes": 0, "rx_bytes": 0, "errors": 0}
        self._backlog: collections.deque = collections.deque(maxlen=BACKLOG_LINES)
        self._line_buf = bytearray()

        self._waiters_lock = threading.Lock()
        self._waiters: list[dict] = []

        self._stop_ev = threading.Event()
        self._rx_thread: threading.Thread | None = None

    def detect_device(self) -> str | None:
        if self._serial_factory is not None:
            return f"mock://{self.name}"
        if os.path.exists(self.symlink):
            return os.path.realpath(self.symlink)
        return None

    def status(self) -> dict:
        dev = self.device if self.is_open else self.detect_device()
        present = dev is not None
        conn = "connected" if (self.is_open and present) else ("closed" if present else "absent")
        return {
            "port": self.name,
            "slot": f"AUX:{self.name}",
            "label": self.label,
            "symlink": self.symlink,
            "device": dev,
            "present": present,
            "open": self.is_open,
            "conn": conn,
            "baud": self.baud,
            "parity": self.parity,
            "stopbits": self.stopbits,
            "rtscts": self.rtscts if self.hw_flow else False,
            "dtr": self.dtr if self.hw_flow else None,
            "rts": self.rts if self.hw_flow else None,
            "hw_flow": self.hw_flow,
            "max_baud": self.max_baud,
            "note": self.note,
            "counters": dict(self.counters),
            "last_error": self.last_error,
        }

    def backlog_snapshot(self, limit: int = 200) -> list[dict]:
        with self._lock:
            items = list(self._backlog)
        if limit > 0 and len(items) > limit:
            items = items[-limit:]
        return items

    def clear_history(self) -> None:
        with self._lock:
            self._backlog.clear()
            self._line_buf.clear()

    def configure(self, open_port=None, baud=None, parity=None, stopbits=None,
                  rtscts=None, dtr=None, rts=None) -> dict:
        prev = (self.baud, self.parity, self.stopbits, self.rtscts, self.dtr, self.rts)
        if baud is not None:
            b = int(baud)
            if b < 300 or b > self.max_baud:
                raise AuxSerialError(
                    f"baud {b} out of range for {self.name} (300..{self.max_baud})"
                )
            self.baud = b
        if parity is not None:
            p = str(parity).upper()
            if p not in PARITY_MAP:
                raise AuxSerialError(f"invalid parity {parity!r} (use N, E, O)")
            self.parity = p
        if stopbits is not None:
            sb = int(stopbits)
            if sb not in (1, 2):
                raise AuxSerialError(f"invalid stopbits {stopbits!r} (use 1 or 2)")
            self.stopbits = sb
        if rtscts is not None:
            if bool(rtscts) and not self.hw_flow:
                raise AuxSerialError(f"hardware flow control (RTS/CTS) not supported on {self.name}")
            self.rtscts = bool(rtscts)
        if dtr is not None:
            if not self.hw_flow:
                raise AuxSerialError(f"DTR not supported on {self.name}")
            self.dtr = bool(dtr)
        if rts is not None:
            if not self.hw_flow:
                raise AuxSerialError(f"RTS not supported on {self.name}")
            self.rts = bool(rts)

        want_open = self.is_open if open_port is None else bool(open_port)
        try:
            if not want_open:
                self._close()
            else:
                reopen_needed = (
                    not self.is_open
                    or self.baud != prev[0]
                    or self.parity != prev[1]
                    or self.stopbits != prev[2]
                    or self.rtscts != prev[3]
                )
                if reopen_needed:
                    self._open()
                elif self.hw_flow and self._ser is not None:
                    self._apply_modem_lines()
        except Exception:
            self.baud, self.parity, self.stopbits, self.rtscts, self.dtr, self.rts = prev
            self._hub._broadcast_port(self.name, "status", self.status())
            raise

        st = self.status()
        self._hub._broadcast_port(self.name, "status", st)
        return st

    def _apply_modem_lines(self) -> None:
        ser = self._ser
        if ser is None or not self.hw_flow:
            return
        try:
            ser.dtr = bool(self.dtr)
            if not self.rtscts:
                ser.rts = bool(self.rts)
        except Exception:
            pass

    def _open(self) -> None:
        self._close()
        dev = self.detect_device()
        if not dev:
            raise AuxSerialError(f"port {self.name} not present ({self.symlink})")
        if self._serial_factory is not None:
            ser = self._serial_factory(
                self.name, dev, self.baud, self.parity, self.stopbits, self.rtscts
            )
        else:
            if serial is None:
                raise AuxSerialError("pyserial not installed")
            ser = serial.Serial()
            ser.port = dev
            ser.baudrate = self.baud
            ser.bytesize = serial.EIGHTBITS
            ser.parity = {"N": serial.PARITY_NONE, "E": serial.PARITY_EVEN,
                          "O": serial.PARITY_ODD}[self.parity]
            ser.stopbits = serial.STOPBITS_ONE if self.stopbits == 1 else serial.STOPBITS_TWO
            ser.rtscts = bool(self.rtscts and self.hw_flow)
            ser.timeout = 0.05
            ser.write_timeout = 2.0
            if self.hw_flow:
                ser.dtr = bool(self.dtr)
                if not ser.rtscts:
                    ser.rts = bool(self.rts)
            ser.open()
        with self._lock:
            self._ser = ser
            self.device = dev
            self.is_open = True
            self.last_error = None
            self._stop_ev.clear()
        if self.hw_flow:
            self._apply_modem_lines()
        self._rx_thread = threading.Thread(
            target=self._rx_loop, name=f"aux-{self.name}", daemon=True
        )
        self._rx_thread.start()

    def _close(self) -> None:
        self._stop_ev.set()
        with self._lock:
            ser = self._ser
            self._ser = None
            self.is_open = False
            self.device = None
        if self._rx_thread and self._rx_thread.is_alive():
            if threading.current_thread() is not self._rx_thread:
                self._rx_thread.join(timeout=1.0)
        self._rx_thread = None
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass

    def _rx_loop(self) -> None:
        while not self._stop_ev.is_set():
            with self._lock:
                ser = self._ser
            if ser is None:
                break
            try:
                waiting = getattr(ser, "in_waiting", 0)
                chunk = ser.read(waiting or 1)
            except Exception as e:
                if self._stop_ev.is_set():
                    break
                self.counters["errors"] += 1
                self.last_error = str(e)
                self._close()
                self._hub._broadcast_port(self.name, "status", self.status())
                break
            if not chunk:
                continue
            self._handle_rx(bytes(chunk))

    def _handle_rx(self, chunk: bytes) -> None:
        now_ms = round(time.time() * 1000)
        now_s = time.time()
        self.counters["rx_bytes"] += len(chunk)

        # Record completed lines in rolling backlog
        with self._lock:
            self._line_buf.extend(chunk)
            while True:
                idx = self._line_buf.find(b"\n")
                if idx < 0:
                    if len(self._line_buf) > 4096:
                        txt = self._line_buf.decode("utf-8", errors="replace")
                        self._backlog.append({"ts": now_s, "text": txt})
                        self._line_buf.clear()
                    break
                raw_ln = bytes(self._line_buf[:idx]).rstrip(b"\r")
                del self._line_buf[:idx + 1]
                self._backlog.append({
                    "ts": now_s,
                    "text": raw_ln.decode("utf-8", errors="replace"),
                })

        # Deliver to active txrx waiters
        with self._waiters_lock:
            for w in list(self._waiters):
                w["buf"].extend(chunk)
                w["last_rx"] = time.monotonic()
                w["ev"].set()

        # Broadcast SSE data event
        self._hub._broadcast_port(self.name, "data", {
            "port": self.name,
            "slot": f"AUX:{self.name}",
            "ts": now_ms,
            "b64": base64.b64encode(chunk).decode("ascii"),
        })

    def _ensure_open(self) -> None:
        if not self.is_open:
            self._open()
            self._hub._broadcast_port(self.name, "status", self.status())

    def write(self, text: str | None = None, hex_str: str | None = None,
              newline: bool = False) -> dict:
        if hex_str is not None and hex_str != "":
            payload = _parse_hex(hex_str)
        elif text is not None:
            s = str(text)
            if newline and not s.endswith(("\n", "\r")):
                s += "\n"
            payload = s.encode("utf-8")
        else:
            raise AuxSerialError("provide 'text' or 'hex'")

        self._ensure_open()
        with self._tx_lock:
            with self._lock:
                ser = self._ser
            if ser is None:
                raise AuxSerialError(f"port {self.name} is closed")
            try:
                ser.write(payload)
                ser.flush()
            except Exception as e:
                self.counters["errors"] += 1
                self.last_error = str(e)
                raise AuxSerialError(f"write failed on {self.name}: {e}") from e
        self.counters["tx_bytes"] += len(payload)
        return {
            "port": self.name,
            "bytes": len(payload),
            "tx_hex": payload.hex(" ").upper(),
        }

    def txrx(self, text: str | None = None, hex_str: str | None = None,
             newline: bool = False, expect: str | None = None,
             regex: bool = False, timeout_ms: int = 1000,
             idle_ms: int = 50) -> dict:
        self._ensure_open()
        timeout_s = max(0.05, min(30.0, float(timeout_ms) / 1000.0))
        idle_s = max(0.01, min(5.0, float(idle_ms) / 1000.0))
        rx_re = re.compile(expect) if (expect and regex) else None

        waiter = {"buf": bytearray(), "ev": threading.Event(), "last_rx": None}
        with self._waiters_lock:
            self._waiters.append(waiter)
        t0 = time.monotonic()
        try:
            tx_info = {"bytes": 0, "tx_hex": ""}
            if text is not None or (hex_str is not None and hex_str != ""):
                tx_info = self.write(text=text, hex_str=hex_str, newline=newline)

            deadline = time.monotonic() + timeout_s
            matched = False
            timed_out = False
            while True:
                now = time.monotonic()
                rem = deadline - now
                if rem <= 0:
                    timed_out = True
                    break

                with self._waiters_lock:
                    cur = bytes(waiter["buf"])
                    last_rx = waiter["last_rx"]

                if expect is not None and cur:
                    decoded = cur.decode("utf-8", errors="replace")
                    if (rx_re.search(decoded) if rx_re else (expect in decoded)):
                        matched = True
                        break
                elif expect is None and last_rx is not None:
                    since = now - last_rx
                    if since >= idle_s:
                        matched = True
                        break
                    wait_t = min(rem, idle_s - since)
                    waiter["ev"].clear()
                    waiter["ev"].wait(wait_t)
                    continue

                waiter["ev"].clear()
                waiter["ev"].wait(min(rem, 0.05))

            with self._waiters_lock:
                raw_rx = bytes(waiter["buf"])
        finally:
            with self._waiters_lock:
                if waiter in self._waiters:
                    self._waiters.remove(waiter)

        latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
        if expect is None and raw_rx:
            matched = True
            timed_out = False
        return {
            "port": self.name,
            "tx_bytes": tx_info["bytes"],
            "tx_hex": tx_info["tx_hex"],
            "rx_len": len(raw_rx),
            "rx_hex": raw_rx.hex(" ").upper(),
            "rx_text": raw_rx.decode("utf-8", errors="replace"),
            "matched": matched,
            "timed_out": timed_out,
            "latency_ms": latency_ms,
        }


class AuxSerialHub:
    """Multi-port manager for isolated auxiliary UART/RS232 ports + SSE fan-out."""

    def __init__(self, port_specs: dict | None = None, serial_factory=None,
                 keepalive_s: float = KEEPALIVE_S):
        specs = port_specs or DEFAULT_PORTS
        self.keepalive_s = keepalive_s
        self._subs_lock = threading.Lock()
        self._subs: set[_Subscriber] = set()
        self._ports: dict[str, _AuxPort] = {
            name.upper(): _AuxPort(name.upper(), spec, self, serial_factory=serial_factory)
            for name, spec in specs.items()
        }

    def _norm(self, port: str) -> str:
        name = str(port or "").strip().upper()
        if name.startswith("AUX:"):
            name = name[4:]
        if name not in self._ports:
            raise AuxSerialError(
                f"unknown aux serial port {port!r} (valid: {sorted(self._ports)})"
            )
        return name

    def _broadcast_port(self, port_name: str, event: str, payload: dict) -> None:
        with self._subs_lock:
            targets = [s for s in self._subs if not s.ports or port_name in s.ports]
        for sub in targets:
            sub.push(event, payload)

    def info_summary(self) -> dict:
        ports = {k: p.status() for k, p in self._ports.items()}
        present = [k for k, v in ports.items() if v["present"]]
        return {
            "present": bool(present),
            "ports": {k: {"present": v["present"], "device": v["device"], "open": v["open"]}
                      for k, v in ports.items()},
        }

    def status(self, port: str | None = None) -> dict:
        if port is not None:
            p = self._ports[self._norm(port)]
            return p.status()
        ports = [p.status() for p in self._ports.values()]
        return {
            "present": any(p["present"] for p in ports),
            "ports": ports,
            "bauds": list(VALID_BAUDS),
        }

    def configure(self, port: str, open_port=None, baud=None, parity=None,
                  stopbits=None, rtscts=None, dtr=None, rts=None) -> dict:
        p = self._ports[self._norm(port)]
        return p.configure(
            open_port=open_port, baud=baud, parity=parity, stopbits=stopbits,
            rtscts=rtscts, dtr=dtr, rts=rts,
        )

    def write(self, port: str, text: str | None = None, hex_str: str | None = None,
              newline: bool = False) -> dict:
        p = self._ports[self._norm(port)]
        return p.write(text=text, hex_str=hex_str, newline=newline)

    def txrx(self, port: str, text: str | None = None, hex_str: str | None = None,
             newline: bool = False, expect: str | None = None, regex: bool = False,
             timeout_ms: int = 1000, idle_ms: int = 50) -> dict:
        p = self._ports[self._norm(port)]
        return p.txrx(
            text=text, hex_str=hex_str, newline=newline, expect=expect,
            regex=regex, timeout_ms=timeout_ms, idle_ms=idle_ms,
        )

    def clear(self, port: str | None = None) -> None:
        if port is not None:
            self._ports[self._norm(port)].clear_history()
        else:
            for p in self._ports.values():
                p.clear_history()

    def close_all(self) -> None:
        for p in self._ports.values():
            p._close()

    def stream_sse(self, ports: list[str] | None = None, backlog: int = 200):
        if ports:
            wanted = {self._norm(p) for p in ports if p}
        else:
            wanted = set(self._ports.keys())
        sub = _Subscriber(wanted)
        with self._subs_lock:
            self._subs.add(sub)
        try:
            yield "retry: 2000\n\n"
            for name in sorted(wanted):
                p = self._ports[name]
                yield f"event: status\ndata: {json.dumps(p.status())}\n\n"
                if backlog > 0:
                    lines = p.backlog_snapshot(backlog)
                    if lines:
                        payload = {"port": name, "slot": f"AUX:{name}", "lines": lines}
                        yield f"event: backlog\ndata: {json.dumps(payload)}\n\n"
            while True:
                try:
                    ev, payload = sub.q.get(timeout=self.keepalive_s)
                    yield f"event: {ev}\ndata: {json.dumps(payload)}\n\n"
                except queue.Empty:
                    yield ": keepalive\n\n"
        finally:
            sub.closed = True
            with self._subs_lock:
                self._subs.discard(sub)
