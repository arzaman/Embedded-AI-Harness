"""Isolated CAN 2.0A/B bench instrument (MeatPi Ollie V2 / generic SocketCAN & SLCAN).

Supports two Linux backends transparently under one REST/SSE/MCP contract:
  * "socketcan" — native Linux SocketCAN (socket.AF_CAN) for gs_usb (1209:2323)
                  or any canX network interface (preferred when available).
  * "slcan"     — direct Lawicel/SLCAN serial protocol over /dev/MEATPI-CAN0
                  (16d0:1261) with zero external daemon dependencies.

Provides deterministic on-Pi HIL primitives:
  * Single / burst TX, cyclic Periodic TX jobs, Request-Reply (OBD-II/UDS/SDO)
  * Virtual ECU / OBD-II auto-responder rules with fault injection (delay/drop)
  * Filtered / triggered capture with Pi-clock epoch timestamps
  * Shared SSE live bus stream (never blocks automated tests)
"""
import collections
import glob
import json
import os
import select
import socket
import struct
import subprocess
import threading
import time

try:
    import serial
except ImportError:  # pragma: no cover
    serial = None


class CANError(Exception):
    pass


DEFAULT_SLCAN_SYMLINK = "/dev/MEATPI-CAN0"
OLLIE_SLCAN_VID = "16d0"
OLLIE_SLCAN_PID = "1261"
DEFAULT_IFACE = "can0"

SLCAN_BITRATES = {
    10_000: "S0",
    20_000: "S1",
    50_000: "S2",
    100_000: "S3",
    125_000: "S4",
    250_000: "S5",
    500_000: "S6",
    800_000: "S7",
    1_000_000: "S8",
}

CAN_EFF_FLAG = 0x80000000
CAN_RTR_FLAG = 0x40000000
CAN_ERR_FLAG = 0x20000000
CAN_SFF_MASK = 0x000007FF
CAN_EFF_MASK = 0x1FFFFFFF
CAN_FRAME_FMT = "=IB3x8s"
CAN_FRAME_SIZE = struct.calcsize(CAN_FRAME_FMT)

HISTORY_MAX = 1000
SUB_QUEUE_MAX = 1024
KEEPALIVE_S = 15.0


def parse_can_id(val) -> int:
    if isinstance(val, int):
        return val
    return int(str(val).strip(), 0)


def parse_hex_data(val) -> bytes:
    if val is None or val == "":
        return b""
    if isinstance(val, (bytes, bytearray)):
        return bytes(val)
    if isinstance(val, list):
        return bytes(int(x) & 0xFF for x in val)
    clean = str(val).replace("0x", "").replace("0X", "").replace(" ", "").replace(",", "").replace("-", "")
    if len(clean) % 2 != 0:
        raise CANError("CAN data hex must have an even number of digits")
    data = bytes.fromhex(clean)
    if len(data) > 8:
        raise CANError("Classic CAN 2.0 payload max 8 bytes")
    return data


def encode_slcan_frame(arb_id: int, data: bytes, extended: bool = False, rtr: bool = False) -> bytes:
    if len(data) > 8:
        raise CANError("CAN payload max 8 bytes")
    dlc = len(data)
    if extended:
        if not (0 <= arb_id <= CAN_EFF_MASK):
            raise CANError("extended CAN ID out of 29-bit range")
        if rtr:
            return f"R{arb_id:08X}{dlc}\r".encode("ascii")
        return f"T{arb_id:08X}{dlc}{data.hex().upper()}\r".encode("ascii")
    if not (0 <= arb_id <= CAN_SFF_MASK):
        raise CANError("standard CAN ID out of 11-bit range (set extended=true for 29-bit)")
    if rtr:
        return f"r{arb_id:03X}{dlc}\r".encode("ascii")
    return f"t{arb_id:03X}{dlc}{data.hex().upper()}\r".encode("ascii")


def decode_slcan_line(line: bytes) -> dict | None:
    """Parse a Lawicel/SLCAN frame line (without trailing \\r) into a frame dict."""
    if not line:
        return None
    try:
        s = line.decode("ascii")
    except UnicodeDecodeError:
        return None
    kind = s[0]
    if kind not in ("t", "T", "r", "R"):
        return None
    extended = kind in ("T", "R")
    rtr = kind in ("r", "R")
    id_len = 8 if extended else 3
    if len(s) < 1 + id_len + 1:
        return None
    try:
        arb_id = int(s[1:1 + id_len], 16)
        dlc = int(s[1 + id_len], 16)
    except ValueError:
        return None
    if dlc > 8:
        return None
    if rtr:
        data = b""
    else:
        hex_part = s[2 + id_len:2 + id_len + dlc * 2]
        if len(hex_part) != dlc * 2:
            return None
        try:
            data = bytes.fromhex(hex_part)
        except ValueError:
            return None
    return {"id": arb_id, "extended": extended, "rtr": rtr, "dlc": dlc, "data": data}


def _decode_slcan_flags(code: int) -> list[str]:
    names = []
    bits = (
        (0x01, "RX_FIFO_FULL"),
        (0x02, "TX_FIFO_FULL"),
        (0x04, "ERROR_WARNING"),
        (0x08, "DATA_OVERRUN"),
        (0x20, "ERROR_PASSIVE"),
        (0x40, "ARBITRATION_LOST"),
        (0x80, "BUS_ERROR"),
    )
    for mask, label in bits:
        if code & mask:
            names.append(label)
    return names


def _sysfs_read(path: str) -> str | None:
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def find_can_hardware(iface: str = DEFAULT_IFACE,
                      slcan_device: str | None = None) -> tuple[str | None, str | None, dict]:
    """Return (backend, target, meta): prefers native SocketCAN if present, else SLCAN."""
    if os.path.isdir(f"/sys/class/net/{iface}"):
        return "socketcan", iface, {"source": "netdev", "iface": iface}
    if slcan_device:
        if os.path.exists(slcan_device):
            return "slcan", os.path.realpath(slcan_device), {"source": "config", "path": slcan_device}
        return None, None, {"source": "config", "path": slcan_device}
    if os.path.exists(DEFAULT_SLCAN_SYMLINK):
        return "slcan", os.path.realpath(DEFAULT_SLCAN_SYMLINK), {"source": "symlink", "path": DEFAULT_SLCAN_SYMLINK}
    for dev in sorted(glob.glob("/sys/bus/usb/devices/*")):
        name = os.path.basename(dev)
        if ":" in name or name.startswith("usb"):
            continue
        vid = (_sysfs_read(dev + "/idVendor") or "").lower()
        pid = (_sysfs_read(dev + "/idProduct") or "").lower()
        if vid != OLLIE_SLCAN_VID or pid != OLLIE_SLCAN_PID:
            continue
        for ifp in sorted(glob.glob(f"{dev}/{name}:*")):
            tdir = ifp + "/tty"
            ttys = sorted(os.listdir(tdir)) if os.path.isdir(tdir) else []
            if ttys:
                node = "/dev/" + ttys[0]
                if os.path.exists(node):
                    return "slcan", node, {"source": "sysfs", "vid_pid": f"{vid}:{pid}"}
    return None, None, {}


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


class _SlcanTransport:
    """Direct Lawicel/SLCAN serial transport (no slcand required)."""

    def __init__(self, device: str, baud: int = 115200, serial_factory=None):
        self.device = device
        self.baud = baud
        self._factory = serial_factory
        self._ser = None
        self._lock = threading.Lock()
        self.fw_version: str | None = None
        self.serial_num: str | None = None
        self.flags: int = 0
        self._buf = bytearray()

    def _cmd(self, text: str, expect_prefix: str | None = None) -> bytes:
        self._ser.reset_input_buffer()
        self._ser.write((text + "\r").encode("ascii"))
        self._ser.flush()
        deadline = time.monotonic() + 0.35
        out = bytearray()
        while time.monotonic() < deadline:
            chunk = self._ser.read(self._ser.in_waiting or 1)
            if chunk:
                out.extend(chunk)
                if b"\r" in out or b"\x07" in out:
                    break
                if expect_prefix and len(out) >= 9:
                    break
        return bytes(out)

    def open(self, bitrate: int, listen_only: bool = False, loopback: bool = False) -> None:
        if loopback:
            raise CANError("loopback is not supported by SLCAN V1320 firmware (available with gs_usb SocketCAN)")
        code = SLCAN_BITRATES.get(int(bitrate))
        if not code:
            raise CANError(f"unsupported bitrate {bitrate} (valid: {sorted(SLCAN_BITRATES)})")
        with self._lock:
            self._close_locked()
            if self._factory is not None:
                self._ser = self._factory(self.device, self.baud)
            else:
                if serial is None:
                    raise CANError("pyserial not installed")
                self._ser = serial.Serial(self.device, self.baud, timeout=0.02, write_timeout=1.0)
            self._buf.clear()
            self._cmd("C")  # ignore BEL if already closed
            v = self._cmd("V")
            if v.startswith(b"V"):
                self.fw_version = v.split(b"\r")[0].decode("ascii", "replace")
            n = self._cmd("N", expect_prefix="N")
            if n.startswith(b"N"):
                self.serial_num = n.split(b"\r")[0][1:].decode("ascii", "replace")
            self._cmd("Z0")  # disable 16-bit HW counter suffix; Pi epoch_ms used
            r = self._cmd(code)
            if b"\x07" in r:
                self._close_locked()
                raise CANError(f"SLCAN rejected bitrate command {code}")
            r = self._cmd("L" if listen_only else "O")
            if b"\x07" in r:
                self._close_locked()
                raise CANError("SLCAN failed to open CAN channel")
            self.flags = 0

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def _close_locked(self) -> None:
        if self._ser is not None:
            try:
                self._ser.write(b"C\r")
                self._ser.flush()
            except Exception:
                pass
            try:
                self._ser.close()
            except Exception:
                pass
            self._ser = None
        self._buf.clear()

    def send(self, arb_id: int, data: bytes, extended: bool = False, rtr: bool = False) -> None:
        wire = encode_slcan_frame(arb_id, data, extended, rtr)
        with self._lock:
            if self._ser is None:
                raise CANError("CAN channel is down")
            self._ser.write(wire)
            self._ser.flush()

    def poll_rx(self) -> list[dict]:
        frames = []
        with self._lock:
            if self._ser is None:
                return frames
            waiting = getattr(self._ser, "in_waiting", 0)
            chunk = self._ser.read(waiting or 1)
        if not chunk:
            return frames
        self._buf.extend(chunk)
        while True:
            idx = self._buf.find(b"\r")
            if idx < 0:
                if len(self._buf) > 512:
                    self._buf.clear()
                break
            line = bytes(self._buf[:idx]).lstrip(b"\x07\n")
            del self._buf[:idx + 1]
            if not line:
                continue
            if line.startswith(b"F") and len(line) >= 3:
                try:
                    self.flags = int(line[1:3], 16)
                except ValueError:
                    pass
                continue
            f = decode_slcan_line(line)
            if f is not None:
                frames.append(f)
        return frames

    def poll_flags(self) -> None:
        with self._lock:
            if self._ser is None:
                return
            try:
                self._ser.write(b"F\r")
                self._ser.flush()
            except OSError:
                pass


class _SocketCANTransport:
    """Native Linux SocketCAN transport (gs_usb / candleLight / any canX)."""

    def __init__(self, iface: str = DEFAULT_IFACE):
        self.iface = iface
        self._sock = None
        self._lock = threading.Lock()
        self.fw_version = "SocketCAN"
        self.serial_num = None
        self.flags = 0

    def open(self, bitrate: int, listen_only: bool = False,
             loopback: bool = False, restart_ms: int = 0) -> None:
        if not hasattr(socket, "AF_CAN"):
            raise CANError("SocketCAN (AF_CAN) not available on this OS")
        subprocess.run(["ip", "link", "set", self.iface, "down"],
                       capture_output=True, text=True)
        base_cmd = ["ip", "link", "set", self.iface, "up", "type", "can",
                    "bitrate", str(int(bitrate))]
        if listen_only:
            base_cmd += ["listen-only", "on"]
        if loopback:
            base_cmd += ["loopback", "on"]
        cmd = base_cmd + (["restart-ms", str(int(restart_ms))] if int(restart_ms) > 0 else [])
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0 and int(restart_ms) > 0:
            err_txt = (r.stderr or r.stdout).lower()
            if "restart" in err_txt or "not supported" in err_txt:
                r = subprocess.run(base_cmd, capture_output=True, text=True)
        if r.returncode != 0:
            raise CANError(f"ip link up failed: {(r.stderr or r.stdout).strip()}")
        subprocess.run(["ip", "link", "set", self.iface, "txqueuelen", "1000"],
                       capture_output=True, text=True)
        with self._lock:
            self._close_sock_locked()
            s = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
            s.bind((self.iface,))
            s.setblocking(False)
            self._sock = s

    def _close_sock_locked(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def close(self) -> None:
        with self._lock:
            self._close_sock_locked()
        subprocess.run(["ip", "link", "set", self.iface, "down"],
                       capture_output=True, text=True)

    def send(self, arb_id: int, data: bytes, extended: bool = False, rtr: bool = False) -> None:
        if len(data) > 8:
            raise CANError("CAN payload max 8 bytes")
        cid = int(arb_id)
        if extended:
            cid = (cid & CAN_EFF_MASK) | CAN_EFF_FLAG
        else:
            cid = cid & CAN_SFF_MASK
        if rtr:
            cid |= CAN_RTR_FLAG
        pkt = struct.pack(CAN_FRAME_FMT, cid, len(data), data.ljust(8, b"\x00"))
        with self._lock:
            if self._sock is None:
                raise CANError("CAN channel is down")
            self._sock.send(pkt)

    def poll_rx(self) -> list[dict]:
        with self._lock:
            s = self._sock
        if s is None:
            return []
        rd, _, _ = select.select([s], [], [], 0.02)
        if not rd:
            return []
        frames = []
        while True:
            try:
                pkt = s.recv(CAN_FRAME_SIZE)
            except BlockingIOError:
                break
            except OSError:
                break
            if len(pkt) < CAN_FRAME_SIZE:
                break
            cid, dlc, raw = struct.unpack(CAN_FRAME_FMT, pkt)
            if cid & CAN_ERR_FLAG:
                continue
            ext = bool(cid & CAN_EFF_FLAG)
            rtr = bool(cid & CAN_RTR_FLAG)
            arb = (cid & CAN_EFF_MASK) if ext else (cid & CAN_SFF_MASK)
            frames.append({"id": arb, "extended": ext, "rtr": rtr,
                           "dlc": min(dlc, 8), "data": b"" if rtr else raw[:min(dlc, 8)]})
        return frames

    def link_details(self) -> dict:
        try:
            out = subprocess.check_output(
                ["ip", "-details", "-json", "link", "show", self.iface],
                text=True, timeout=2,
            )
            arr = json.loads(out)
            if arr:
                info = arr[0].get("linkinfo", {}).get("info_data", {})
                return {
                    "bus_state": info.get("state"),
                    "berr_counter": info.get("berr_counter"),
                }
        except Exception:
            pass
        return {}

    def poll_flags(self) -> None:
        pass


class CANBus:
    """Coordinated CAN 2.0A/B bench service with Periodic TX, Virtual ECU Responder, Capture & SSE."""

    def __init__(self, iface: str = DEFAULT_IFACE, slcan_device: str | None = None,
                 bitrate: int = 500_000, transport_factory=None,
                 keepalive_s: float = KEEPALIVE_S):
        self._iface = iface
        self._slcan_device = slcan_device
        self._transport_factory = transport_factory
        self.keepalive_s = keepalive_s

        self._lock = threading.Lock()
        self._transport = None
        self.backend: str | None = None
        self.device: str | None = None
        self.up = False
        self.bitrate = int(bitrate)
        self.listen_only = False
        self.loopback = False
        self.restart_ms = 0

        self.counters = {"tx_frames": 0, "rx_frames": 0, "responder_replies": 0, "tx_errors": 0}
        self._hist_lock = threading.Lock()
        self._history: collections.deque = collections.deque(maxlen=HISTORY_MAX)
        self._seq = 0

        self._subs_lock = threading.Lock()
        self._subs: set[_Subscriber] = set()

        # Request-reply waiters and capture sessions
        self._waiters_lock = threading.Lock()
        self._waiters: list[dict] = []

        # Periodic TX jobs: name -> dict
        self._jobs_lock = threading.Lock()
        self._jobs: dict[str, dict] = {}

        # Virtual ECU / OBD-II auto-responder rules: name -> dict
        self._rules_lock = threading.Lock()
        self._rules: dict[str, dict] = {}

        self._stop_ev = threading.Event()
        self._rx_thread: threading.Thread | None = None
        self._tx_thread: threading.Thread | None = None

    def _detect(self) -> tuple[str | None, str | None, dict]:
        if self._transport_factory is not None:
            return "mock", "mock://can0", {"source": "mock"}
        return find_can_hardware(self._iface, self._slcan_device)

    def _format_frame(self, direction: str, arb_id: int, data: bytes,
                      extended: bool, rtr: bool, source: str = "bus",
                      note: str | None = None) -> dict:
        with self._hist_lock:
            self._seq += 1
            entry = {
                "seq": self._seq,
                "ts_ms": round(time.time() * 1000),
                "dir": direction,
                "source": source,
                "id": arb_id,
                "id_hex": f"0x{arb_id:08X}" if extended else f"0x{arb_id:03X}",
                "extended": bool(extended),
                "rtr": bool(rtr),
                "dlc": len(data),
                "data": data.hex(" ").upper(),
            }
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

    def status(self) -> dict:
        backend, target, meta = self._detect()
        tr = self._transport
        bus_state = "DOWN"
        flags_list = []
        berr = None
        if self.up and tr is not None:
            if self.backend == "socketcan" and hasattr(tr, "link_details"):
                det = tr.link_details()
                bus_state = det.get("bus_state") or "UP"
                berr = det.get("berr_counter")
            else:
                flags_list = _decode_slcan_flags(getattr(tr, "flags", 0))
                if "ERROR_PASSIVE" in flags_list:
                    bus_state = "ERROR-PASSIVE"
                elif "ERROR_WARNING" in flags_list:
                    bus_state = "ERROR-WARNING"
                elif "BUS_ERROR" in flags_list:
                    bus_state = "BUS-ERROR"
                else:
                    bus_state = "ERROR-ACTIVE"
        with self._jobs_lock:
            jobs = [{k: v for k, v in j.items() if not k.startswith("_")}
                    for j in self._jobs.values()]
        with self._rules_lock:
            rules = [dict(r) for r in self._rules.values()]
        return {
            "present": backend is not None,
            "backend": self.backend if self.up else backend,
            "device": self.device if self.up else target,
            "symlink": DEFAULT_SLCAN_SYMLINK if os.path.exists(DEFAULT_SLCAN_SYMLINK) else None,
            "fw_version": getattr(tr, "fw_version", None),
            "serial_num": getattr(tr, "serial_num", None),
            "up": self.up,
            "bus_state": bus_state,
            "error_flags": flags_list,
            "berr_counter": berr,
            "bitrate": self.bitrate,
            "listen_only": self.listen_only,
            "loopback": self.loopback,
            "bitrates": sorted(SLCAN_BITRATES),
            "counters": dict(self.counters),
            "periodic": jobs,
            "responders": rules,
        }

    def configure(self, state: str | None = None, bitrate=None,
                  listen_only=None, loopback=None, restart_ms=None) -> dict:
        prev = (self.bitrate, self.listen_only, self.loopback, self.restart_ms)
        if bitrate is not None:
            b = int(bitrate)
            if b not in SLCAN_BITRATES:
                raise CANError(f"unsupported bitrate {b} (valid: {sorted(SLCAN_BITRATES)})")
            self.bitrate = b
        if listen_only is not None:
            self.listen_only = bool(listen_only)
        if loopback is not None:
            self.loopback = bool(loopback)
        if restart_ms is not None:
            self.restart_ms = max(0, int(restart_ms))

        want_up = self.up if state is None else (str(state).lower() == "up")
        try:
            if not want_up:
                self._bring_down()
            else:
                self._bring_up()
        except Exception:
            self.bitrate, self.listen_only, self.loopback, self.restart_ms = prev
            self._broadcast("status", self.status())
            raise
        st = self.status()
        self._broadcast("status", st)
        return st

    def _bring_up(self) -> None:
        self._bring_down()
        backend, target, _ = self._detect()
        if not backend:
            raise CANError("no CAN adapter found (expected can0 or /dev/MEATPI-CAN0)")
        if self._transport_factory is not None:
            tr = self._transport_factory(target)
        elif backend == "socketcan":
            tr = _SocketCANTransport(target)
        else:
            tr = _SlcanTransport(target)
        if backend == "socketcan":
            tr.open(self.bitrate, self.listen_only, self.loopback, self.restart_ms)
        else:
            tr.open(self.bitrate, self.listen_only, self.loopback)
        with self._lock:
            self._transport = tr
            self.backend = backend
            self.device = target
            self.up = True
            self._stop_ev.clear()
        self._rx_thread = threading.Thread(target=self._rx_loop, name="can-rx", daemon=True)
        self._rx_thread.start()
        self._tx_thread = threading.Thread(target=self._periodic_loop, name="can-tx", daemon=True)
        self._tx_thread.start()

    def _bring_down(self) -> None:
        self._stop_ev.set()
        with self._lock:
            tr = self._transport
            self._transport = None
            self.up = False
            self.backend = None
            self.device = None
        if self._rx_thread and self._rx_thread.is_alive():
            self._rx_thread.join(timeout=1.0)
        if self._tx_thread and self._tx_thread.is_alive():
            self._tx_thread.join(timeout=1.0)
        if tr is not None:
            tr.close()

    def send(self, arb_id=None, data="", extended: bool = False, rtr: bool = False,
             frames: list | None = None, source: str = "api", note: str | None = None) -> dict:
        if not self.up or self._transport is None:
            raise CANError("CAN channel is down — call /api/can/config with state='up' first")
        if self.listen_only:
            raise CANError("CAN channel is in listen-only mode")

        batch = frames if frames is not None else [{"id": arb_id, "data": data,
                                                    "extended": extended, "rtr": rtr}]
        if not batch:
            raise CANError("no frames to send")
        sent = []
        for item in batch:
            cid = parse_can_id(item["id"])
            raw = parse_hex_data(item.get("data", ""))
            ext = bool(item.get("extended", cid > CAN_SFF_MASK))
            is_rtr = bool(item.get("rtr", False))
            delay_ms = float(item.get("delay_ms", 0) or 0)
            if delay_ms > 0:
                time.sleep(delay_ms / 1000.0)
            try:
                self._transport.send(cid, raw, ext, is_rtr)
            except OSError as e:
                self.counters["tx_errors"] += 1
                raise CANError(f"CAN TX failed: {e}") from e
            self.counters["tx_frames"] += 1
            sent.append(self._format_frame("tx", cid, raw, ext, is_rtr, source=source, note=note))
        return {"sent": len(sent), "frames": sent}

    def set_periodic(self, action: str = "set", name: str | None = None,
                     arb_id=None, data="", extended: bool = False,
                     rtr: bool = False, period_ms: float = 100.0,
                     count: int = 0) -> dict:
        act = str(action).lower()
        with self._jobs_lock:
            if act == "clear":
                self._jobs.clear()
            elif act == "stop":
                if not name:
                    raise CANError("name required to stop a periodic job")
                self._jobs.pop(str(name), None)
            elif act == "set":
                if not name:
                    raise CANError("name required for periodic job")
                cid = parse_can_id(arb_id)
                raw = parse_hex_data(data)
                ext = bool(extended or cid > CAN_SFF_MASK)
                pms = float(period_ms)
                if not (10.0 <= pms <= 60_000.0):
                    raise CANError("period_ms must be 10..60000")
                self._jobs[str(name)] = {
                    "name": str(name),
                    "id": cid,
                    "id_hex": f"0x{cid:08X}" if ext else f"0x{cid:03X}",
                    "data": raw.hex(" ").upper(),
                    "extended": ext,
                    "rtr": bool(rtr),
                    "period_ms": pms,
                    "count": max(0, int(count)),
                    "sent": 0,
                    "_raw": raw,
                    "_next_t": time.monotonic(),
                }
            else:
                raise CANError("action must be 'set', 'stop', or 'clear'")
        st = self.status()
        self._broadcast("status", st)
        return st

    def set_responder(self, action: str = "set", rules: list | None = None,
                      rule: dict | None = None, name: str | None = None) -> dict:
        act = str(action).lower()
        with self._rules_lock:
            if act == "clear":
                self._rules.clear()
            elif act == "delete":
                if not name:
                    raise CANError("name required")
                self._rules.pop(str(name), None)
            elif act in ("enable", "disable"):
                if name:
                    if name not in self._rules:
                        raise CANError(f"no responder named {name!r}")
                    self._rules[name]["enabled"] = (act == "enable")
                else:
                    for r in self._rules.values():
                        r["enabled"] = (act == "enable")
            elif act == "set":
                items = rules if rules is not None else ([rule] if rule else [])
                if not items:
                    raise CANError("provide 'rule' or 'rules'")
                for r in items:
                    rname = str(r.get("name") or f"rule_{len(self._rules) + 1}")
                    mid = parse_can_id(r["match_id"])
                    mext = bool(r.get("match_extended", mid > CAN_SFF_MASK))
                    mmask = parse_can_id(r["match_mask"]) if "match_mask" in r and r["match_mask"] is not None else (CAN_EFF_MASK if mext else CAN_SFF_MASK)
                    mpref = parse_hex_data(r.get("match_data_prefix", ""))
                    rid = parse_can_id(r["reply_id"])
                    rext = bool(r.get("reply_extended", rid > CAN_SFF_MASK))
                    rdata = parse_hex_data(r.get("reply_data", ""))
                    self._rules[rname] = {
                        "name": rname,
                        "enabled": bool(r.get("enabled", True)),
                        "match_id": mid,
                        "match_id_hex": f"0x{mid:08X}" if mext else f"0x{mid:03X}",
                        "match_mask": mmask,
                        "match_data_prefix": mpref.hex(" ").upper(),
                        "reply_id": rid,
                        "reply_id_hex": f"0x{rid:08X}" if rext else f"0x{rid:03X}",
                        "reply_extended": rext,
                        "reply_data": rdata.hex(" ").upper(),
                        "delay_ms": max(0, int(r.get("delay_ms", 0))),
                        "drop_next": max(0, int(r.get("drop_next", 0))),
                        "hits": 0,
                    }
            else:
                raise CANError("action must be 'set', 'delete', 'clear', 'enable', or 'disable'")
        st = self.status()
        self._broadcast("status", st)
        return st

    def request(self, arb_id, data="", extended: bool = False, rtr: bool = False,
                reply_id=None, reply_mask=None, reply_prefix="",
                timeout_ms: float = 1000.0) -> dict:
        if not self.up:
            raise CANError("CAN channel is down")
        rid = parse_can_id(reply_id) if reply_id is not None else None
        rmask = parse_can_id(reply_mask) if reply_mask is not None else None
        rpref = parse_hex_data(reply_prefix)

        ev = threading.Event()
        box: dict = {"match": None}
        waiter = {
            "kind": "single",
            "id": rid,
            "mask": rmask,
            "prefix": rpref,
            "ev": ev,
            "box": box,
        }
        with self._waiters_lock:
            self._waiters.append(waiter)
        try:
            t0 = time.monotonic()
            tx = self.send(arb_id, data, extended, rtr, source="request")
            got = ev.wait(timeout=max(0.01, float(timeout_ms) / 1000.0))
            lat_ms = round((time.monotonic() - t0) * 1000.0, 2)
        finally:
            with self._waiters_lock:
                if waiter in self._waiters:
                    self._waiters.remove(waiter)
        if not got or box["match"] is None:
            raise CANError(f"timeout: no matching CAN reply within {timeout_ms} ms")
        return {"tx": tx["frames"][0], "reply": box["match"], "latency_ms": lat_ms}

    def capture(self, duration_ms: float = 1000.0, max_frames: int = 500,
                filter_id=None, filter_mask=None, trigger_id=None,
                timeout_ms: float = 5000.0) -> dict:
        if not self.up:
            raise CANError("CAN channel is down")
        fid = parse_can_id(filter_id) if filter_id is not None else None
        fmask = parse_can_id(filter_mask) if filter_mask is not None else None
        tid = parse_can_id(trigger_id) if trigger_id is not None else None
        cap_max = max(1, min(5000, int(max_frames)))

        trig_ev = threading.Event()
        done_ev = threading.Event()
        collected: list[dict] = []
        waiter = {
            "kind": "capture",
            "filter_id": fid,
            "filter_mask": fmask,
            "trigger_id": tid,
            "triggered": tid is None,
            "trig_ev": trig_ev,
            "done_ev": done_ev,
            "max_frames": cap_max,
            "frames": collected,
        }
        with self._waiters_lock:
            self._waiters.append(waiter)
        try:
            if tid is not None:
                if not trig_ev.wait(timeout=max(0.01, float(timeout_ms) / 1000.0)):
                    return {"triggered": False, "count": 0, "frames": []}
            done_ev.wait(timeout=max(0.01, float(duration_ms) / 1000.0))
        finally:
            with self._waiters_lock:
                if waiter in self._waiters:
                    self._waiters.remove(waiter)
        return {
            "triggered": waiter["triggered"],
            "count": len(collected),
            "truncated": len(collected) >= cap_max,
            "frames": collected,
        }

    def _on_rx_frame(self, raw_f: dict) -> None:
        self.counters["rx_frames"] += 1
        entry = self._format_frame("rx", raw_f["id"], raw_f["data"],
                                   raw_f["extended"], raw_f["rtr"], source="bus")
        data_bytes = raw_f["data"]

        # 1. Notify request-reply waiters and capture sessions
        with self._waiters_lock:
            for w in list(self._waiters):
                if w["kind"] == "single":
                    if w["id"] is not None:
                        mask = w["mask"] if w["mask"] is not None else (CAN_EFF_MASK if raw_f["extended"] else CAN_SFF_MASK)
                        if (raw_f["id"] & mask) != (w["id"] & mask):
                            continue
                    if w["prefix"] and not data_bytes.startswith(w["prefix"]):
                        continue
                    w["box"]["match"] = entry
                    w["ev"].set()
                    self._waiters.remove(w)
                elif w["kind"] == "capture":
                    if not w["triggered"]:
                        if raw_f["id"] == w["trigger_id"]:
                            w["triggered"] = True
                            w["trig_ev"].set()
                        else:
                            continue
                    if w["filter_id"] is not None:
                        mask = w["filter_mask"] if w["filter_mask"] is not None else (CAN_EFF_MASK if raw_f["extended"] else CAN_SFF_MASK)
                        if (raw_f["id"] & mask) != (w["filter_id"] & mask):
                            continue
                    w["frames"].append(entry)
                    if len(w["frames"]) >= w["max_frames"]:
                        w["done_ev"].set()

        # 2. Evaluate Virtual ECU / OBD-II auto-responder rules
        if self.listen_only:
            return
        to_send = []
        with self._rules_lock:
            for r in self._rules.values():
                if not r["enabled"]:
                    continue
                if (raw_f["id"] & r["match_mask"]) != (r["match_id"] & r["match_mask"]):
                    continue
                mpref = parse_hex_data(r["match_data_prefix"]) if r["match_data_prefix"] else b""
                if mpref and not data_bytes.startswith(mpref):
                    continue
                r["hits"] += 1
                if r["drop_next"] > 0:
                    r["drop_next"] -= 1
                    continue
                to_send.append((r["name"], r["reply_id"], parse_hex_data(r["reply_data"]),
                                r["reply_extended"], r["delay_ms"]))

        for rname, rid, rdata, rext, dms in to_send:
            def _fire(rn=rname, cid=rid, db=rdata, ex=rext, delay=dms):
                if delay > 0:
                    time.sleep(delay / 1000.0)
                if not self.up:
                    return
                try:
                    self.send(cid, db, extended=ex, source="responder", note=rn)
                    self.counters["responder_replies"] += 1
                except CANError:
                    pass
            if dms > 0:
                threading.Thread(target=_fire, daemon=True).start()
            else:
                _fire()

    def _rx_loop(self) -> None:
        last_flag_poll = time.monotonic()
        while not self._stop_ev.is_set():
            tr = self._transport
            if tr is None:
                break
            try:
                frames = tr.poll_rx()
            except OSError:
                time.sleep(0.2)
                continue
            for f in frames:
                self._on_rx_frame(f)
            now = time.monotonic()
            if now - last_flag_poll >= 2.0:
                last_flag_poll = now
                tr.poll_flags()

    def _periodic_loop(self) -> None:
        while not self._stop_ev.is_set():
            now = time.monotonic()
            due = []
            with self._jobs_lock:
                for name, j in list(self._jobs.items()):
                    if now >= j["_next_t"]:
                        due.append((name, j["id"], j["_raw"], j["extended"], j["rtr"]))
                        j["sent"] += 1
                        j["_next_t"] = now + j["period_ms"] / 1000.0
                        if j["count"] > 0 and j["sent"] >= j["count"]:
                            del self._jobs[name]
            for name, cid, raw, ext, rtr in due:
                if self.up and not self.listen_only:
                    try:
                        self.send(cid, raw, extended=ext, rtr=rtr, source="periodic", note=name)
                    except CANError:
                        pass
            self._stop_ev.wait(0.005)

    def clear_history(self) -> None:
        with self._hist_lock:
            self._history.clear()

    def stream_sse(self, backlog: int = 150, is_disconnected=None):
        sub = _Subscriber()
        with self._subs_lock:
            self._subs.add(sub)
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
        self._bring_down()
