"""Isolated RS485 & Modbus RTU bench instrument (MeatPi Ollie V2 / generic USB-RS485).

Provides one coordinated owner for the bench RS485 port so automated tests
(Modbus RTU Master, Slave Simulator with fault injection, raw hex TX/RX) and
dashboard live sniffing (SSE) share the port without locking each other out.

Hardware note (Ollie V2): the MAX13487E transceiver switches TX/RX direction
automatically in hardware, so standard serial write/read works without RTS
DE/RE toggling. Physical termination (120 ohm) and bias (220 ohm) switches
cannot be read or toggled by software.
"""
import collections
import glob
import json
import os
import struct
import threading
import time

try:
    import serial
except ImportError:  # pragma: no cover - installed on Pi via python3-serial
    serial = None


class RS485Error(Exception):
    pass


DEFAULT_SYMLINK = "/dev/MEATPI-RS485"
OLLIE_QUAD_VID = "1a86"
OLLIE_QUAD_PID = "55d5"
OLLIE_RS485_IFACE = "06"

VALID_PARITIES = ("N", "E", "O")
VALID_STOPBITS = (1, 2)
VALID_BYTESIZES = (7, 8)
HISTORY_MAX = 500
SUB_QUEUE_MAX = 512
KEEPALIVE_S = 15.0

EXCEPTION_NAMES = {
    1: "Illegal Function",
    2: "Illegal Data Address",
    3: "Illegal Data Value",
    4: "Slave Device Failure",
    5: "Acknowledge",
    6: "Slave Device Busy",
    8: "Memory Parity Error",
}

FC_NAMES = {
    1: "Read Coils",
    2: "Read Discrete Inputs",
    3: "Read Holding Regs",
    4: "Read Input Regs",
    5: "Write Single Coil",
    6: "Write Single Reg",
    15: "Write Multiple Coils",
    16: "Write Multiple Regs",
}


def crc16_modbus(data: bytes) -> int:
    """Standard Modbus RTU CRC-16 (poly 0xA001, init 0xFFFF)."""
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc


def append_crc(pdu: bytes) -> bytes:
    return pdu + struct.pack("<H", crc16_modbus(pdu))


def verify_crc(frame: bytes) -> bool:
    if len(frame) < 4:
        return False
    expected = struct.unpack("<H", frame[-2:])[0]
    return crc16_modbus(frame[:-2]) == expected


def _char_time_ms(baud: int) -> float:
    return 11_000.0 / max(baud, 300)


def default_silent_ms(baud: int) -> float:
    """Inter-frame silence gap (min 25 ms to tolerate USB-UART latency timers)."""
    return max(25.0, 4.0 * _char_time_ms(baud))


def _expected_modbus_req_len(buf: bytearray) -> int:
    """Return expected length of a Modbus RTU request if determinable, else 0."""
    if len(buf) < 2:
        return 0
    fc = buf[1]
    if fc in (1, 2, 3, 4, 5, 6):
        return 8
    if fc in (15, 16):
        if len(buf) >= 7:
            return 9 + buf[6]
    return 0


def decode_modbus_frame(frame: bytes) -> dict | None:
    """Best-effort decode of a Modbus RTU frame (request, response, or exception)."""
    if len(frame) < 4:
        return None
    crc_ok = verify_crc(frame)
    unit = frame[0]
    fc = frame[1]
    body = frame[2:-2]
    info = {
        "unit": unit,
        "fc": fc & 0x7F,
        "fc_name": FC_NAMES.get(fc & 0x7F, f"FC{fc & 0x7F}"),
        "crc_ok": crc_ok,
    }
    if fc & 0x80:
        code = body[0] if body else 0
        info["exception"] = code
        info["exception_name"] = EXCEPTION_NAMES.get(code, f"Exception {code}")
        info["kind"] = "exception"
        return info

    if fc in (1, 2, 3, 4):
        if len(body) == 4:
            addr, qty = struct.unpack(">HH", body)
            info["kind"] = "request"
            info["address"] = addr
            info["count"] = qty
            return info
        if len(body) >= 1 and body[0] == len(body) - 1:
            nbytes = body[0]
            payload = body[1:]
            info["kind"] = "response"
            info["byte_count"] = nbytes
            if fc in (3, 4) and nbytes % 2 == 0:
                info["values"] = list(struct.unpack(f">{nbytes // 2}H", payload))
            else:
                bits = []
                for byte in payload:
                    for bit in range(8):
                        bits.append((byte >> bit) & 1)
                info["values"] = bits
            return info
    elif fc in (5, 6) and len(body) == 4:
        addr, raw_val = struct.unpack(">HH", body)
        info["kind"] = "req_or_resp"
        info["address"] = addr
        info["value"] = (1 if raw_val == 0xFF00 else 0) if fc == 5 else raw_val
        return info
    elif fc in (15, 16):
        if len(body) == 4:
            addr, qty = struct.unpack(">HH", body)
            info["kind"] = "response"
            info["address"] = addr
            info["count"] = qty
            return info
        if len(body) >= 5 and body[4] == len(body) - 5:
            addr, qty, nbytes = struct.unpack(">HHB", body[:5])
            payload = body[5:]
            info["kind"] = "request"
            info["address"] = addr
            info["count"] = qty
            if fc == 16 and nbytes == qty * 2:
                info["values"] = list(struct.unpack(f">{qty}H", payload))
            elif fc == 15:
                bits = []
                for i in range(qty):
                    bits.append((payload[i // 8] >> (i % 8)) & 1)
                info["values"] = bits
            return info
    info["kind"] = "raw"
    return info


def build_modbus_request(unit: int, fc: int, address: int,
                         count: int = 1, values=None) -> tuple[bytes, int]:
    """Build a Modbus RTU request frame and return (frame, expected_reply_len)."""
    unit = int(unit)
    fc = int(fc)
    address = int(address)
    if not (0 <= unit <= 247):
        raise RS485Error("unit must be 0..247")
    if not (0 <= address <= 0xFFFF):
        raise RS485Error("address must be 0..65535")

    if fc in (1, 2):
        count = int(count)
        if not (1 <= count <= 2000):
            raise RS485Error("count must be 1..2000 for FC01/FC02")
        pdu = struct.pack(">BBHH", unit, fc, address, count)
        expected = 5 + (count + 7) // 8
    elif fc in (3, 4):
        count = int(count)
        if not (1 <= count <= 125):
            raise RS485Error("count must be 1..125 for FC03/FC04")
        pdu = struct.pack(">BBHH", unit, fc, address, count)
        expected = 5 + 2 * count
    elif fc == 5:
        if values is None:
            raise RS485Error("FC05 requires 'value' or 'values'")
        val = values[0] if isinstance(values, (list, tuple)) else values
        raw = 0xFF00 if bool(int(val)) else 0x0000
        pdu = struct.pack(">BBHH", unit, fc, address, raw)
        expected = 8
    elif fc == 6:
        if values is None:
            raise RS485Error("FC06 requires 'value' or 'values'")
        val = int(values[0] if isinstance(values, (list, tuple)) else values)
        if not (0 <= val <= 0xFFFF):
            raise RS485Error("register value must be 0..65535")
        pdu = struct.pack(">BBHH", unit, fc, address, val)
        expected = 8
    elif fc == 15:
        if not isinstance(values, (list, tuple)) or not values:
            raise RS485Error("FC15 requires non-empty 'values' list of 0/1")
        qty = len(values)
        if qty > 1968:
            raise RS485Error("FC15 max 1968 coils")
        nbytes = (qty + 7) // 8
        buf = bytearray(nbytes)
        for i, v in enumerate(values):
            if bool(int(v)):
                buf[i // 8] |= 1 << (i % 8)
        pdu = struct.pack(">BBHHB", unit, fc, address, qty, nbytes) + bytes(buf)
        expected = 8
    elif fc == 16:
        if not isinstance(values, (list, tuple)) or not values:
            raise RS485Error("FC16 requires non-empty 'values' list of uint16")
        qty = len(values)
        if qty > 123:
            raise RS485Error("FC16 max 123 registers")
        regs = [int(v) for v in values]
        if any(r < 0 or r > 0xFFFF for r in regs):
            raise RS485Error("register values must be 0..65535")
        pdu = (struct.pack(">BBHHB", unit, fc, address, qty, qty * 2)
               + struct.pack(f">{qty}H", *regs))
        expected = 8
    else:
        raise RS485Error(f"unsupported function code {fc} (supported: 1,2,3,4,5,6,15,16)")
    return append_crc(pdu), (0 if unit == 0 else expected)


def _sysfs_read(path: str) -> str | None:
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def find_rs485_device(configured: str | None = None) -> tuple[str | None, dict]:
    """Locate the RS485 serial device (configured path, symlink, or sysfs probe)."""
    if configured:
        if os.path.exists(configured):
            return os.path.realpath(configured), {"path": configured, "source": "config"}
        return None, {"path": configured, "source": "config"}
    if os.path.exists(DEFAULT_SYMLINK):
        return os.path.realpath(DEFAULT_SYMLINK), {"path": DEFAULT_SYMLINK, "source": "symlink"}
    # Fallback: scan sysfs for Ollie V2 CH344Q (1a86:55d5) interface 06
    for dev in sorted(glob.glob("/sys/bus/usb/devices/*")):
        name = os.path.basename(dev)
        if ":" in name or name.startswith("usb"):
            continue
        vid = (_sysfs_read(dev + "/idVendor") or "").lower()
        pid = (_sysfs_read(dev + "/idProduct") or "").lower()
        if vid != OLLIE_QUAD_VID or pid != OLLIE_QUAD_PID:
            continue
        for iface in sorted(glob.glob(f"{dev}/{name}:*")):
            inum = (_sysfs_read(iface + "/bInterfaceNumber") or "").lower()
            if inum != OLLIE_RS485_IFACE:
                continue
            tty_dir = iface + "/tty"
            ttys = sorted(os.listdir(tty_dir)) if os.path.isdir(tty_dir) else []
            if ttys:
                node = "/dev/" + ttys[0]
                if os.path.exists(node):
                    return node, {"path": node, "source": "sysfs",
                                  "vid_pid": f"{vid}:{pid}", "sysfs": name}
    return None, {}


class _Subscriber:
    def __init__(self, maxlen: int = SUB_QUEUE_MAX):
        self.queue: collections.deque = collections.deque(maxlen=maxlen)
        self.cond = threading.Condition()
        self.closed = False

    def push(self, event: str, payload: dict) -> None:
        with self.cond:
            if self.closed:
                return
            self.queue.append((event, payload))
            self.cond.notify()

    def pop(self, timeout: float):
        with self.cond:
            if not self.queue and not self.closed:
                self.cond.wait(timeout=timeout)
            if self.closed:
                return None
            if not self.queue:
                return ("_ping", None)
            return self.queue.popleft()

    def close(self) -> None:
        with self.cond:
            self.closed = True
            self.cond.notify_all()


class _ModbusSlaveBank:
    """In-memory virtual Modbus RTU slave register map + fault injection."""

    def __init__(self):
        self.enabled = False
        self.units: dict[int, dict[str, dict[int, int]]] = {}
        self.fault = {
            "delay_ms": 0,
            "drop_next": 0,
            "bad_crc_next": 0,
            "exception_code": 0,
            "exception_next": 0,
        }

    def configure(self, enabled: bool | None = None, units: dict | None = None,
                  merge: bool = True, fault: dict | None = None) -> None:
        if enabled is not None:
            self.enabled = bool(enabled)
        if units is not None:
            if not merge:
                self.units = {}
            for uid_raw, banks in units.items():
                uid = int(uid_raw)
                if not (1 <= uid <= 247):
                    raise RS485Error(f"slave unit id must be 1..247 (got {uid})")
                cur = self.units.setdefault(uid, {"holding": {}, "input": {},
                                                  "coils": {}, "discrete": {}})
                for bname in ("holding", "input", "coils", "discrete"):
                    if bname not in banks:
                        continue
                    src = banks[bname]
                    if isinstance(src, list):
                        for idx, val in enumerate(src):
                            cur[bname][idx] = (1 if bool(int(val)) else 0) if bname in ("coils", "discrete") else (int(val) & 0xFFFF)
                    elif isinstance(src, dict):
                        for addr_k, val in src.items():
                            addr = int(addr_k, 0) if isinstance(addr_k, str) else int(addr_k)
                            if not (0 <= addr <= 0xFFFF):
                                raise RS485Error(f"address out of range: {addr}")
                            cur[bname][addr] = (1 if bool(int(val)) else 0) if bname in ("coils", "discrete") else (int(val) & 0xFFFF)
                    else:
                        raise RS485Error(f"bank {bname!r} must be dict or list")
        if fault is not None:
            for k in ("delay_ms", "drop_next", "bad_crc_next", "exception_code", "exception_next"):
                if k in fault and fault[k] is not None:
                    self.fault[k] = max(0, int(fault[k]))

    def snapshot(self) -> dict:
        return {
            "enabled": self.enabled,
            "units": {
                str(uid): {
                    bname: {str(a): v for a, v in sorted(bmap.items())}
                    for bname, bmap in banks.items() if bmap
                }
                for uid, banks in sorted(self.units.items())
            },
            "fault": dict(self.fault),
        }

    def handle_request(self, frame: bytes) -> tuple[bytes | None, dict]:
        """Process a valid-CRC Modbus RTU request; return (reply_bytes|None, meta)."""
        if len(frame) < 4:
            return None, {"ignored": "short"}
        unit, fc = frame[0], frame[1]
        if unit != 0 and unit not in self.units:
            return None, {"ignored": "other_unit"}

        # Fault injection: drop request
        if self.fault["drop_next"] > 0:
            self.fault["drop_next"] -= 1
            return None, {"fault": "dropped"}

        # Fault injection: forced exception
        if self.fault["exception_code"] > 0:
            exc_code = self.fault["exception_code"]
            if self.fault["exception_next"] > 0:
                self.fault["exception_next"] -= 1
                if self.fault["exception_next"] == 0:
                    self.fault["exception_code"] = 0
            if unit == 0:
                return None, {"fault": f"exception_{exc_code}_broadcast"}
            return self._finalize(struct.pack(">BBB", unit, fc | 0x80, exc_code),
                                  {"fault": f"exception_{exc_code}"})

        # Broadcast (unit 0): apply writes to all units, no reply
        targets = list(self.units.values()) if unit == 0 else [self.units[unit]]
        body = frame[2:-2]
        reply_pdu = None
        meta: dict = {}

        if fc in (1, 2) and len(body) == 4:
            addr, qty = struct.unpack(">HH", body)
            if not (1 <= qty <= 2000):
                reply_pdu = struct.pack(">BBB", unit, fc | 0x80, 3)
            else:
                bname = "coils" if fc == 1 else "discrete"
                bank = targets[0][bname]
                nbytes = (qty + 7) // 8
                out = bytearray(nbytes)
                for i in range(qty):
                    if bank.get(addr + i, 0):
                        out[i // 8] |= 1 << (i % 8)
                reply_pdu = struct.pack(">BBB", unit, fc, nbytes) + bytes(out)
        elif fc in (3, 4) and len(body) == 4:
            addr, qty = struct.unpack(">HH", body)
            if not (1 <= qty <= 125):
                reply_pdu = struct.pack(">BBB", unit, fc | 0x80, 3)
            else:
                bname = "holding" if fc == 3 else "input"
                bank = targets[0][bname]
                vals = [bank.get(addr + i, 0) & 0xFFFF for i in range(qty)]
                reply_pdu = struct.pack(">BBB", unit, fc, qty * 2) + struct.pack(f">{qty}H", *vals)
        elif fc == 5 and len(body) == 4:
            addr, raw = struct.unpack(">HH", body)
            if raw not in (0x0000, 0xFF00):
                reply_pdu = struct.pack(">BBB", unit, fc | 0x80, 3)
            else:
                val = 1 if raw == 0xFF00 else 0
                for t in targets:
                    t["coils"][addr] = val
                reply_pdu = frame[:-2]
        elif fc == 6 and len(body) == 4:
            addr, val = struct.unpack(">HH", body)
            for t in targets:
                t["holding"][addr] = val
            reply_pdu = frame[:-2]
        elif fc == 15 and len(body) >= 5 and body[4] == len(body) - 5:
            addr, qty, _ = struct.unpack(">HHB", body[:5])
            payload = body[5:]
            if not (1 <= qty <= 1968):
                reply_pdu = struct.pack(">BBB", unit, fc | 0x80, 3)
            else:
                for i in range(qty):
                    bit = (payload[i // 8] >> (i % 8)) & 1
                    for t in targets:
                        t["coils"][addr + i] = bit
                reply_pdu = struct.pack(">BBHH", unit, fc, addr, qty)
        elif fc == 16 and len(body) >= 5 and body[4] == len(body) - 5:
            addr, qty, nbytes = struct.unpack(">HHB", body[:5])
            if not (1 <= qty <= 123) or nbytes != qty * 2:
                reply_pdu = struct.pack(">BBB", unit, fc | 0x80, 3)
            else:
                vals = struct.unpack(f">{qty}H", body[5:])
                for i, v in enumerate(vals):
                    for t in targets:
                        t["holding"][addr + i] = v
                reply_pdu = struct.pack(">BBHH", unit, fc, addr, qty)
        else:
            reply_pdu = struct.pack(">BBB", unit, fc | 0x80, 1)

        if unit == 0:
            return None, {"broadcast": True}
        return self._finalize(reply_pdu, meta)

    def _finalize(self, pdu: bytes, meta: dict) -> tuple[bytes, dict]:
        frame = append_crc(pdu)
        if self.fault["bad_crc_next"] > 0:
            self.fault["bad_crc_next"] -= 1
            frame = frame[:-1] + bytes([frame[-1] ^ 0xFF])
            meta["fault"] = "bad_crc"
        if self.fault["delay_ms"] > 0:
            meta["delay_ms"] = self.fault["delay_ms"]
        return frame, meta


class RS485Bus:
    """Coordinated RS485 & Modbus RTU controller with passive SSE bus sniffer."""

    def __init__(self, device: str | None = None, baud: int = 9600,
                 parity: str = "N", stopbits: int = 1, bytesize: int = 8,
                 inter_frame_ms: float = 20.0, serial_factory=None,
                 keepalive_s: float = KEEPALIVE_S):
        self._configured_device = device
        self._serial_factory = serial_factory
        self.keepalive_s = keepalive_s
        self.baud = int(baud)
        self.parity = parity
        self.stopbits = int(stopbits)
        self.bytesize = int(bytesize)
        self.inter_frame_ms = float(inter_frame_ms)

        self._lock = threading.Lock()          # serializes port ownership & config
        self._ser = None
        self._ser_dev = None
        self._last_tx_end = 0.0
        self._pause_bg = threading.Event()     # pauses passive/slave loop for master TX/RX
        self._stop_ev = threading.Event()
        self._bg_thread: threading.Thread | None = None

        self.slave = _ModbusSlaveBank()
        self.counters = {
            "tx_frames": 0, "rx_frames": 0, "crc_errors": 0,
            "exceptions": 0, "timeouts": 0, "slave_replies": 0,
        }
        self._hist_lock = threading.Lock()
        self._history: collections.deque = collections.deque(maxlen=HISTORY_MAX)
        self._seq = 0
        self._subs_lock = threading.Lock()
        self._subs: set[_Subscriber] = set()

    def _resolve(self) -> tuple[str | None, dict]:
        if self._serial_factory is not None:
            return self._configured_device or "mock://rs485", {"source": "mock"}
        return find_rs485_device(self._configured_device)

    def _open_port_locked(self):
        dev, _ = self._resolve()
        if not dev:
            raise RS485Error("RS485 device not found (expected /dev/MEATPI-RS485)")
        if self._ser is not None and self._ser_dev == dev and getattr(self._ser, "is_open", True):
            return self._ser
        self._close_port_locked()
        if self._serial_factory is not None:
            self._ser = self._serial_factory(dev, self.baud, self.bytesize,
                                             self.parity, self.stopbits)
        else:
            if serial is None:
                raise RS485Error("pyserial not installed")
            self._ser = serial.Serial(
                port=dev, baudrate=self.baud, bytesize=self.bytesize,
                parity=self.parity, stopbits=self.stopbits,
                timeout=0.01, write_timeout=2.0,
            )
        self._ser_dev = dev
        return self._ser

    def _close_port_locked(self):
        if self._ser is not None:
            try:
                self._ser.close()
            except Exception:
                pass
            self._ser = None
            self._ser_dev = None

    def _ensure_bg(self):
        with self._subs_lock:
            need = bool(self._subs) or self.slave.enabled
        if need and (self._bg_thread is None or not self._bg_thread.is_alive()):
            self._stop_ev.clear()
            self._bg_thread = threading.Thread(target=self._bg_loop,
                                               name="rs485-bg", daemon=True)
            self._bg_thread.start()

    def _record(self, direction: str, raw: bytes, source: str = "bus",
                latency_ms: float | None = None, note: str | None = None) -> dict:
        decoded = decode_modbus_frame(raw)
        if decoded and not decoded.get("crc_ok") and direction == "rx":
            self.counters["crc_errors"] += 1
        if decoded and decoded.get("exception"):
            self.counters["exceptions"] += 1
        with self._hist_lock:
            self._seq += 1
            entry = {
                "seq": self._seq,
                "ts_ms": round(time.time() * 1000),
                "dir": direction,
                "source": source,
                "hex": raw.hex(" ").upper(),
                "len": len(raw),
                "modbus": decoded,
            }
            if latency_ms is not None:
                entry["latency_ms"] = round(latency_ms, 2)
            if note:
                entry["note"] = note
            self._history.append(entry)
        self._broadcast("frame", entry)
        return entry

    def _broadcast(self, event: str, payload: dict) -> None:
        with self._subs_lock:
            targets = list(self._subs)
        for sub in targets:
            sub.push(event, payload)

    def _mode(self) -> str:
        if self.slave.enabled:
            return "slave"
        with self._subs_lock:
            if self._subs:
                return "sniffer"
        return "idle"

    def status(self) -> dict:
        dev, meta = self._resolve()
        ports = {}
        for key, name in (("rs485", "MEATPI-RS485"), ("can0", "MEATPI-CAN0"),
                          ("rs232", "MEATPI-RS232"), ("uarta", "MEATPI-UARTA"),
                          ("uartb", "MEATPI-UARTB")):
            p = "/dev/" + name
            if os.path.exists(p):
                ports[key] = os.path.basename(os.path.realpath(p))
        return {
            "present": dev is not None,
            "device": dev,
            "symlink": DEFAULT_SYMLINK if os.path.exists(DEFAULT_SYMLINK) else None,
            "source": meta.get("source"),
            "adapter_ports": ports,
            "mode": self._mode(),
            "baud": self.baud,
            "bytesize": self.bytesize,
            "parity": self.parity,
            "stopbits": self.stopbits,
            "inter_frame_ms": self.inter_frame_ms,
            "silent_ms": round(default_silent_ms(self.baud), 1),
            "slave": self.slave.snapshot(),
            "counters": dict(self.counters),
        }

    def configure(self, baud=None, parity=None, stopbits=None,
                  bytesize=None, inter_frame_ms=None) -> dict:
        if baud is not None:
            b = int(baud)
            if not (300 <= b <= 500000):
                raise RS485Error("baud must be 300..500000")
            self.baud = b
        if parity is not None:
            p = str(parity).upper()
            if p not in VALID_PARITIES:
                raise RS485Error(f"parity must be one of {VALID_PARITIES}")
            self.parity = p
        if stopbits is not None:
            sb = int(stopbits)
            if sb not in VALID_STOPBITS:
                raise RS485Error(f"stopbits must be one of {VALID_STOPBITS}")
            self.stopbits = sb
        if bytesize is not None:
            bs = int(bytesize)
            if bs not in VALID_BYTESIZES:
                raise RS485Error(f"bytesize must be one of {VALID_BYTESIZES}")
            self.bytesize = bs
        if inter_frame_ms is not None:
            ifm = float(inter_frame_ms)
            if not (0 <= ifm <= 5000):
                raise RS485Error("inter_frame_ms must be 0..5000")
            self.inter_frame_ms = ifm
        self._pause_bg.set()
        try:
            with self._lock:
                self._close_port_locked()
        finally:
            self._pause_bg.clear()
        st = self.status()
        self._broadcast("status", st)
        return st

    def configure_slave(self, enabled=None, units=None, merge: bool = True,
                        fault=None) -> dict:
        self._pause_bg.set()
        try:
            with self._lock:
                self.slave.configure(enabled=enabled, units=units,
                                     merge=merge, fault=fault)
                if self.slave.enabled:
                    self._open_port_locked()
        finally:
            self._pause_bg.clear()
        self._ensure_bg()
        st = self.status()
        self._broadcast("status", st)
        return st

    def _read_framed_locked(self, ser, timeout_ms: float, silent_ms: float,
                            expected_len: int = 0) -> bytes:
        deadline = time.monotonic() + timeout_ms / 1000.0
        silent_s = max(0.004, silent_ms / 1000.0)
        buf = bytearray()
        last_rx = None
        while True:
            now = time.monotonic()
            if now >= deadline:
                break
            if not expected_len and buf and last_rx is not None and (now - last_rx) >= silent_s:
                break
            if expected_len and len(buf) >= expected_len:
                break
            waiting = getattr(ser, "in_waiting", 0)
            chunk = ser.read(waiting or 1)
            if chunk:
                buf.extend(chunk)
                last_rx = time.monotonic()
                # Short-circuit standard Modbus exception reply (always 5 bytes)
                if expected_len and len(buf) == 5 and (buf[1] & 0x80) and verify_crc(bytes(buf)):
                    break
                if expected_len and len(buf) >= expected_len and verify_crc(bytes(buf[:expected_len])):
                    return bytes(buf[:expected_len])
        return bytes(buf)

    def txrx(self, raw: bytes, timeout_ms: float = 500.0,
             silent_ms: float | None = None, expected_len: int = 0,
             source: str = "txrx") -> dict:
        if not raw:
            raise RS485Error("nothing to transmit")
        if self.slave.enabled:
            raise RS485Error("busy: Modbus slave simulator is active — disable it before sending master requests")
        sil = float(silent_ms) if silent_ms is not None else default_silent_ms(self.baud)
        self._pause_bg.set()
        try:
            with self._lock:
                ser = self._open_port_locked()
                # Respect inter-frame pause between consecutive transactions
                gap_s = (self.inter_frame_ms / 1000.0) - (time.monotonic() - self._last_tx_end)
                if gap_s > 0:
                    time.sleep(gap_s)
                if hasattr(ser, "reset_input_buffer"):
                    ser.reset_input_buffer()
                t0 = time.monotonic()
                ser.write(raw)
                if hasattr(ser, "flush"):
                    ser.flush()
                self.counters["tx_frames"] += 1
                self._record("tx", raw, source=source)

                if timeout_ms <= 0:
                    self._last_tx_end = time.monotonic()
                    return {"tx_hex": raw.hex(" ").upper(), "rx_hex": "", "rx_len": 0,
                            "latency_ms": 0.0, "timed_out": False}

                reply = self._read_framed_locked(ser, timeout_ms, sil, expected_len)
                elapsed_ms = (time.monotonic() - t0) * 1000.0
                self._last_tx_end = time.monotonic()
        except OSError as e:
            with self._lock:
                self._close_port_locked()
            raise RS485Error(f"serial error: {e}") from e
        finally:
            self._pause_bg.clear()

        if not reply:
            self.counters["timeouts"] += 1
            return {"tx_hex": raw.hex(" ").upper(), "rx_hex": "", "rx_len": 0,
                    "latency_ms": round(elapsed_ms, 2), "timed_out": True,
                    "modbus": None}

        self.counters["rx_frames"] += 1
        rec = self._record("rx", reply, source=source, latency_ms=elapsed_ms)
        return {
            "tx_hex": raw.hex(" ").upper(),
            "rx_hex": reply.hex(" ").upper(),
            "rx_len": len(reply),
            "latency_ms": round(elapsed_ms, 2),
            "timed_out": False,
            "modbus": rec["modbus"],
        }

    def modbus_request(self, unit: int, fc: int, address: int,
                       count: int = 1, values=None,
                       timeout_ms: float = 500.0) -> dict:
        req, expected = build_modbus_request(unit, fc, address, count, values)
        res = self.txrx(req, timeout_ms=(0 if unit == 0 else timeout_ms),
                        expected_len=expected, source="modbus_master")
        if unit == 0:
            return {"broadcast": True, **res}
        if res["timed_out"]:
            raise RS485Error(f"timeout: no reply from unit {unit} FC{fc} @{address} within {timeout_ms} ms")
        dec = res.get("modbus") or {}
        if not dec.get("crc_ok"):
            raise RS485Error(f"CRC mismatch on reply: {res['rx_hex']}")
        if dec.get("unit") != int(unit):
            raise RS485Error(f"unexpected unit {dec.get('unit')} (expected {unit})")
        if dec.get("exception"):
            raise RS485Error(f"Modbus exception {dec['exception']} ({dec.get('exception_name')})")
        return {
            "unit": int(unit),
            "fc": int(fc),
            "address": int(address),
            "values": dec.get("values"),
            "value": dec.get("value"),
            "crc_ok": True,
            **res,
        }

    def _bg_loop(self) -> None:
        buf = bytearray()
        last_rx = None
        while not self._stop_ev.is_set():
            with self._subs_lock:
                has_subs = bool(self._subs)
            if not has_subs and not self.slave.enabled:
                with self._lock:
                    self._close_port_locked()
                return
            if self._pause_bg.is_set():
                buf.clear()
                last_rx = None
                time.sleep(0.02)
                continue
            try:
                with self._lock:
                    if self._pause_bg.is_set():
                        continue
                    try:
                        ser = self._open_port_locked()
                    except RS485Error:
                        time.sleep(0.5)
                        continue
                    waiting = getattr(ser, "in_waiting", 0)
                    chunk = ser.read(waiting or 1)
                    if chunk:
                        buf.extend(chunk)
                        last_rx = time.monotonic()
                        # Fast-path in slave mode: complete valid-CRC request -> reply immediately
                        if self.slave.enabled:
                            req_len = _expected_modbus_req_len(buf)
                            if req_len and len(buf) >= req_len and verify_crc(bytes(buf[:req_len])):
                                frame = bytes(buf[:req_len])
                                del buf[:req_len]
                                last_rx = time.monotonic() if buf else None
                            else:
                                continue
                        else:
                            continue
                    else:
                        if not buf or last_rx is None:
                            continue
                        sil_s = default_silent_ms(self.baud) / 1000.0
                        if (time.monotonic() - last_rx) < sil_s:
                            continue
                        frame = bytes(buf)
                        buf.clear()
                        last_rx = None
                    self.counters["rx_frames"] += 1
                    self._record("rx", frame, source="slave" if self.slave.enabled else "sniffer")

                    if self.slave.enabled and verify_crc(frame):
                        reply, meta = self.slave.handle_request(frame)
                        if meta.get("delay_ms"):
                            time.sleep(meta["delay_ms"] / 1000.0)
                        if reply:
                            ser.write(reply)
                            if hasattr(ser, "flush"):
                                ser.flush()
                            self.counters["tx_frames"] += 1
                            self.counters["slave_replies"] += 1
                            self._record("tx", reply, source="slave",
                                         note=meta.get("fault"))
                            self._broadcast("status", self.status())
                        elif meta.get("fault"):
                            self._broadcast("status", self.status())
            except OSError:
                with self._lock:
                    self._close_port_locked()
                buf.clear()
                last_rx = None
                time.sleep(0.5)

    def clear_history(self) -> None:
        with self._hist_lock:
            self._history.clear()

    def stream_sse(self, backlog: int = 100, is_disconnected=None):
        sub = _Subscriber()
        with self._subs_lock:
            self._subs.add(sub)
        self._ensure_bg()
        try:
            sub.push("status", self.status())
            if backlog > 0:
                with self._hist_lock:
                    hist = list(self._history)[-min(backlog, HISTORY_MAX):]
                if hist:
                    sub.push("backlog", {"frames": hist})
            yield b"retry: 2000\n\n"
            last_send = time.monotonic()
            poll_s = min(1.0, self.keepalive_s)
            while True:
                if is_disconnected and is_disconnected():
                    break
                item = sub.pop(timeout=poll_s)
                if item is None:
                    break
                ev, payload = item
                if ev == "_ping":
                    if is_disconnected and is_disconnected():
                        break
                    if (time.monotonic() - last_send) >= self.keepalive_s:
                        last_send = time.monotonic()
                        yield b": ping\n\n"
                else:
                    last_send = time.monotonic()
                    body = json.dumps(payload, separators=(",", ":"))
                    yield f"event: {ev}\ndata: {body}\n\n".encode("utf-8")
        finally:
            sub.close()
            with self._subs_lock:
                self._subs.discard(sub)

    def shutdown(self) -> None:
        self._stop_ev.set()
        with self._lock:
            self._close_port_locked()
