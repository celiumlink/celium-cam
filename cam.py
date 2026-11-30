"""celium cam: the PC side of the camera node. One command starts all of it:

    python cam.py                                 USB, finds the XIAO by its USB vendor id; page on http://127.0.0.1:8771
    python cam.py --port COM7
    python cam.py --wifi 192.168.1.50  Wi-Fi strategy (firmware env "wifi")

Parts: a reader thread (transport.py: USB or Wi-Fi), the detection jobs (jobs.py: queue + worker, YOLO on this PC), the web
page (page.html) and the celium event bus (ids and counts only). The node calls nothing; celium pulls its pictures and
runs the model. No picture leaves the PC: the server binds to 127.0.0.1 and refuses other Host headers.
"""
import argparse
import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import jobs  # noqa: E402
import transport  # noqa: E402

SHA = re.compile(r"[0-9a-f]{64}")


def bus():
    """emit() of the celium event bus (tools/celium_events.py in the home-repo checkout), or a no-op without it."""
    for d in (os.environ.get("CELIUM_TOOLS"), Path.home() / "home-repo" / "tools"):
        if d and (Path(d) / "celium_events.py").is_file():
            sys.path.insert(0, str(d))
            import celium_events
            return celium_events.emit
    return lambda kind, **f: None


emit = bus()


class Node:
    """The camera node as celium sees it: identity card, link state, rates, latest result."""

    def __init__(self, strategy, url):
        self.t, self.url = strategy, url
        self.hello, self.state, self.connected, self.error, self.made = {}, {}, False, "", ""
        self.rx = self.rx_bytes = 0
        self.rate = 0.0
        self.counts = None
        self.minute = {"frames": 0, "t": time.time()}
        self.lock = threading.Lock()

    @property
    def id(self):
        return self.hello.get("node", "cam-unknown")

    def card(self):
        """The node identity card: key/value, the same form as node.tsv of the celium plug-in cells."""
        h = self.hello
        return [("id", self.id), ("label", "celium cam " + self.id[4:]), ("role", "camera node"), ("kind", "camera"),
                ("zone", "Z0 device"), ("parent", "console"), ("board", "Seeed Studio XIAO ESP32S3 Sense"),
                ("usb", "303A:1001" if self.t.name == "usb" else ""), ("mac", h.get("mac", "")),
                ("chip", f"{h.get('chip', '')} rev {h.get('rev', '')}"), ("flash", str(h.get("flash", ""))),
                ("psram", str(h.get("psram", ""))), ("sensor", h.get("sensor", "")), ("firmware", h.get("fw", "")),
                ("transport", self.t.name), ("port", self.t.where), ("calls", "none: celium pulls the pictures"),
                ("capabilities", "camera, object detection"),
                ("model", (WORKER.det.path.name if WORKER else "off") + " (on the PC)"),
                ("made", self.made), ("url", self.url)]

    def write_card(self):
        d = jobs.OUT / "cells" / self.id
        d.mkdir(parents=True, exist_ok=True)
        (d / "node.tsv").write_text("key\tvalue\n" + "".join(f"{k}\t{v}\n" for k, v in self.card()), encoding="utf-8")

    def send(self, cmd):
        with self.lock:
            self.t.send(cmd)
        if cmd.get("cmd") not in ("ping", "hello") and self.hello:       # the automatic commands at connect are not logged
            emit("cam.cmd", node=self.id, cmd=cmd.get("cmd"))

    def loop(self, settings):
        while True:
            try:
                self.t.open()
                self.send({"cmd": "hello"})
                self.send(dict(settings, cmd="set"))
                self.send({"cmd": "start"})
                self.connected, self.error, ping = True, "", 0
                while True:
                    with self.lock:
                        m = self.t.read()
                    if time.time() - ping > 2:
                        self.send({"cmd": "ping"}); ping = time.time()
                    if not m:
                        continue
                    if m[0] == "json":
                        kind = m[1].get("type")
                        if kind == "hello":       # the monitor reads /api/cell and emits plugin.connect / .disconnect
                            if m[1] != self.hello:
                                self.made = time.strftime("%Y-%m-%dT%H:%M:%S%z")
                            self.hello = m[1]
                            self.write_card()
                        elif kind == "state":
                            self.state = m[1]
                    else:
                        self.frame(*m[1:])
                    self.tick()
            except Exception as e:
                self.connected, self.error = False, f"{type(e).__name__}: {e}"
                self.t.close()
                time.sleep(2)

    def frame(self, meta, jpg):
        self.rx += 1
        self.rx_bytes += len(jpg)
        self.minute["frames"] += 1
        jobs.add(jpg, {"node": self.id, "t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "pc_time": round(time.time(), 3),
                       "seq": meta["seq"], "device_ms": meta["ms"], "transport": self.t.name})

    def tick(self):
        m = self.minute
        dt = time.time() - m["t"]
        if dt >= 60:
            self.rate = m["frames"] / dt
            emit("cam.minute", node=self.id, frames=m["frames"], analysed=WORKER.done if WORKER else 0,
                 skipped=WORKER.skipped if WORKER else 0, ms=round(WORKER.ms) if WORKER else 0)
            self.minute = {"frames": 0, "t": time.time()}

    def detected(self, data):
        counts = {}
        for d in data["dets"]:
            counts[d["label"]] = counts.get(d["label"], 0) + 1
        if counts != self.counts:                      # the bus gets a line only when the scene changes
            self.counts = counts
            emit("cam.detect.change", node=self.id, frame=data["frame"][:16], n=len(data["dets"]), counts=counts)


NODE: Node = None
WORKER: jobs.Worker = None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, body, kind="application/json", code=200):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def ok(self):   # no other site may use this server through the browser
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        return host in ("127.0.0.1", "localhost")

    def do_GET(self):
        if not self.ok():
            return self.send({"error": "host"}, code=403)
        p = self.path.split("?")[0]
        if p == "/":
            return self.send((HERE / "page.html").read_bytes(), "text/html; charset=utf-8")
        if p == "/api/state":
            n, w = NODE, WORKER
            return self.send({"node": n.hello, "device": n.state, "connected": n.connected, "error": n.error,
                              "transport": n.t.name, "where": n.t.where, "rx": n.rx, "rx_mb": round(n.rx_bytes / 2**20, 1),
                              "detect": {"on": w.enabled, "done": w.done, "skipped": w.skipped, "ms": round(w.ms),
                                         "model": w.det.path.name, "conf": w.det.conf},
                              "jobs": jobs.counts(), "latest": jobs.latest()})
        if p == "/api/cell":   # 200 only while the board is connected: the monitor reads a 503 as "unplugged"
            if not (NODE.connected and NODE.hello):
                return self.send({"error": "not connected", "id": NODE.id}, code=503)
            return self.send(dict(NODE.card()))
        if p.startswith("/api/frame/") and SHA.fullmatch(s := p[11:].removesuffix(".jpg")):
            f = jobs.frame_path(s)
            return self.send(f.read_bytes(), "image/jpeg") if f.exists() else self.send({"error": "gone"}, code=404)
        if p.startswith("/api/job/") and SHA.fullmatch(s := p[9:]):
            return self.send(jobs.get(s) or {"error": "none"})
        self.send({"error": "not found"}, code=404)

    def do_POST(self):
        if not self.ok() or self.headers.get("Origin", "http://127.0.0.1").split("//")[-1].rsplit(":", 1)[0] not in ("127.0.0.1", "localhost"):
            return self.send({"error": "host"}, code=403)
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        except ValueError:
            return self.send({"error": "json"}, code=400)
        if self.path == "/api/cmd":
            cmd = {k: v for k, v in body.items() if k in ("cmd", "res", "q", "fps")}
            if cmd.get("cmd") not in ("start", "stop", "set", "hello"):
                return self.send({"error": "cmd"}, code=400)
            if not NODE.connected:
                return self.send({"error": "not connected"}, code=409)
            NODE.send(cmd)
            return self.send({"ok": 1})
        if self.path == "/api/detect":
            WORKER.enabled = bool(body.get("on"))
            if "conf" in body:
                WORKER.det.conf = min(0.95, max(0.05, float(body["conf"])))
            return self.send({"ok": 1})
        self.send({"error": "not found"}, code=404)


def main():
    global NODE, WORKER
    ap = argparse.ArgumentParser(description="celium cam: camera node + object detection on this PC")
    ap.add_argument("--port", help="COM port (default: find the Espressif USB device)")
    ap.add_argument("--wifi", metavar="HOST", help="use the Wi-Fi strategy with this node address")
    ap.add_argument("--http", type=int, default=8771, help="port of the page on 127.0.0.1")
    ap.add_argument("--model", default=os.environ.get("CELIUM_CAM_MODEL"),
                    help="model file (default: models/yolo11n.pt here, else celium's copy)")
    ap.add_argument("--get-model", action="store_true", help=f"download {jobs.MODEL_NAME} (5.6 MB, AGPL-3.0) into models/, then stop")
    ap.add_argument("--res", default="VGA")
    ap.add_argument("--q", type=int, default=12)
    ap.add_argument("--fps", type=float, default=5)
    a = ap.parse_args()

    if a.get_model:
        print(f"downloading {jobs.MODEL_URL} ...", flush=True)
        print(f"saved {jobs.get_model()}")
        return
    model = jobs.find_model(a.model)
    if not model:
        sys.exit(f"No detection model {'at ' + a.model if a.model else 'found'}.\n"
                 f"Run once:  python cam.py --get-model   (downloads {jobs.MODEL_NAME}, 5.6 MB, AGPL-3.0, into models/)\n"
                 f"or give a file:  python cam.py --model PATH")
    url = f"http://127.0.0.1:{a.http}"
    jobs.init()
    print(f"loading {model} ...", flush=True)
    det = jobs.Detector(model)
    strategy = transport.WifiTransport(a.wifi) if a.wifi else transport.UsbTransport(a.port)
    NODE = Node(strategy, url)
    WORKER = jobs.Worker(det, NODE.detected)
    WORKER.start()
    threading.Thread(target=NODE.loop, args=({"res": a.res, "q": a.q, "fps": a.fps},), daemon=True, name="celium-cam-reader").start()
    ThreadingHTTPServer.allow_reuse_address = False   # on Windows "reuse" lets a second copy bind the same port silently
    srv = ThreadingHTTPServer(("127.0.0.1", a.http), Handler)
    print(f"celium cam on {url}  transport={strategy.name}  out={jobs.OUT}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if NODE.connected:
            try:
                NODE.send({"cmd": "stop"})
            except Exception:
                pass


if __name__ == "__main__":
    main()
