"""Transport strategies on the PC side. Same interface for USB and Wi-Fi: open(), read(), send(), close().

read() gives one message or None:  ("json", dict)  or  ("frame", {"seq", "ms", "w", "h"}, jpeg bytes).
The protocol is in firmware/src/transport.h.
"""
import json
import struct
import time
import urllib.parse
import urllib.request
import zlib

ESPRESSIF_VID = 0x303A
MAGIC = b"CEL1"
MAX_PACKET = 4 << 20


def find_port():
    """The COM port of the first Espressif native-USB device (the XIAO ESP32S3), or None."""
    from serial.tools import list_ports
    for p in list_ports.comports():
        if p.vid == ESPRESSIF_VID:
            return p.device
    return None


class Transport:
    name = "?"
    where = ""

    def open(self): ...
    def read(self): ...
    def send(self, cmd): ...
    def close(self): ...


class UsbTransport(Transport):
    """Packets on the USB serial line (CDC). port=None: find the board by its USB vendor id."""
    name = "usb"

    def __init__(self, port=None):
        self.port, self.ser, self.buf, self.bad = port, None, bytearray(), 0

    def open(self):
        import serial
        port = self.port or find_port()
        if not port:
            raise OSError("no Espressif USB device (VID 303A)")
        s = serial.Serial()
        s.port, s.baudrate, s.timeout = port, 115200, 0.05
        s.dtr = s.rts = False          # DTR/RTS on this USB line reset the chip; keep both low
        s.open()
        self.ser, self.where, self.buf = s, port, bytearray()
        return self

    def read(self):
        while True:
            msg = self._parse()
            if msg:
                return msg
            chunk = self.ser.read(max(1, min(self.ser.in_waiting, 65536)))
            if not chunk:
                return None
            self.buf += chunk

    def _parse(self):
        b = self.buf
        while True:
            i = b.find(MAGIC)
            if i < 0:
                del b[:max(0, len(b) - 3)]          # keep a possible half magic
                return None
            if i:
                del b[:i]                           # boot text or a broken packet before the magic
            if len(b) < 13:
                return None
            kind, n, crc = chr(b[4]), *struct.unpack_from("<II", b, 5)
            if kind not in "JF" or n > MAX_PACKET:
                del b[:4]; self.bad += 1; continue
            if len(b) < 13 + n:
                return None
            body = bytes(b[13:13 + n])
            if zlib.crc32(body) != crc:
                del b[:4]; self.bad += 1; continue
            del b[:13 + n]
            if kind == "J":
                try:
                    return ("json", json.loads(body))
                except ValueError:
                    self.bad += 1; continue
            seq, ms, w, h = struct.unpack_from("<IIHH", body)
            return ("frame", {"seq": seq, "ms": ms, "w": w, "h": h}, body[12:])

    def send(self, cmd):
        self.ser.write((json.dumps(cmd, separators=(",", ":")) + "\n").encode())

    def close(self):
        if self.ser:
            try:
                self.ser.close()
            except OSError:
                pass
        self.ser = None


class WifiTransport(Transport):
    """HTTP on the node (firmware env "wifi"). The PC pulls; nothing listens on the PC's network side."""
    name = "wifi"

    def __init__(self, host):
        self.host, self.where = host, host
        self.queue, self.seq, self.fps, self.run = [], 0, 5.0, False
        self.next_frame = self.next_state = 0.0

    def _get(self, path, timeout=3):
        with urllib.request.urlopen(f"http://{self.host}{path}", timeout=timeout) as r:
            return r.read(), r.headers

    def open(self):
        body, _ = self._get("/hello")
        self.queue = [("json", json.loads(body))]
        return self

    def read(self):
        if self.queue:
            return self.queue.pop(0)
        now = time.time()
        if now >= self.next_state:
            self.next_state = now + 1
            body, _ = self._get("/state")
            st = json.loads(body)
            self.run, self.fps = bool(st.get("run")), float(st.get("fps") or 5)
            return ("json", st)
        if self.run and now >= self.next_frame:
            self.next_frame = now + 1 / max(self.fps, 0.1)
            try:
                body, h = self._get("/frame")
            except urllib.error.HTTPError:
                return None
            seq = int(h.get("X-Seq") or 0)
            if seq != self.seq:
                self.seq = seq
                return ("frame", {"seq": seq, "ms": int(h.get("X-Ms") or 0), "w": 0, "h": 0}, body)
        time.sleep(0.02)
        return None

    def send(self, cmd):
        body, _ = self._get("/cmd?c=" + urllib.parse.quote(json.dumps(cmd, separators=(",", ":"))))
        if cmd.get("cmd") in ("hello",):
            self.queue.append(("json", json.loads(self._get("/hello")[0])))

    def close(self):
        pass
