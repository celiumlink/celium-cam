"""celium cam: USB packet parser, detection job queue, and (when ultralytics + the model are on this PC) one detection."""
import json
import struct
import sys
import zlib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import jobs  # noqa: E402
import transport  # noqa: E402


def packet(kind, body):
    return b"CEL1" + kind.encode() + struct.pack("<II", len(body), zlib.crc32(body)) + body


class FakeSerial:
    def __init__(self, data):
        self.data = bytearray(data)

    @property
    def in_waiting(self):
        return len(self.data)

    def read(self, n):
        out = bytes(self.data[:n]); del self.data[:n]; return out


def usb(data):
    t = transport.UsbTransport("COMX")
    t.ser = FakeSerial(data)
    return t


def test_parser_skips_boot_text_and_bad_crc_and_splits_frames():
    hello = packet("J", json.dumps({"type": "hello", "node": "cam-1"}).encode())
    jpg = b"\xff\xd8" + b"x" * 5000 + b"\xff\xd9"
    frame = packet("F", struct.pack("<IIHH", 7, 1234, 640, 480) + jpg)
    broken = bytearray(packet("J", b'{"a":1}')); broken[-1] ^= 1
    t = usb(b"ESP-ROM boot text\r\n" + bytes(broken) + hello + frame)
    assert t.read() == ("json", {"type": "hello", "node": "cam-1"})
    kind, meta, body = t.read()
    assert kind == "frame" and meta == {"seq": 7, "ms": 1234, "w": 640, "h": 480} and body == jpg
    assert t.read() is None and t.bad == 1


def test_claim_takes_newest_and_skips_older(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "OUT", tmp_path)
    monkeypatch.setattr(jobs, "DB", tmp_path / "jobs.sqlite")
    monkeypatch.setattr(jobs, "FRAMES", tmp_path / "frames")
    jobs.init()
    names = [jobs.add(b"frame %d" % i, {"node": "cam-1", "seq": i}) for i in range(3)]
    assert jobs.add(b"frame 2", {"node": "cam-1", "seq": 9}) == names[2]          # same picture, same job
    j, old = jobs.claim()
    assert j["name"] == names[2] and j["cfg"]["frame"] == names[2] and sorted(old) == sorted(names[:2])
    assert not jobs.frame_path(names[0]).exists() and jobs.frame_path(names[2]).exists()
    jobs.update(names[2], state="done", data={"dets": []})
    assert jobs.latest()["name"] == names[2] and jobs.counts() == {"done": 1, "skipped": 2}


MODEL = jobs.find_model()
REPO = Path(__file__).resolve().parents[1]


def test_find_model_order_and_get_model(tmp_path, monkeypatch):
    here, celium = tmp_path / "repo" / "models" / "yolo11n.pt", tmp_path / "celium" / "yolo11n.pt"
    monkeypatch.setattr(jobs, "MODEL_PLACES", (here, celium))
    assert jobs.find_model() is None and jobs.find_model(tmp_path / "none.pt") is None
    src = tmp_path / "src.pt"
    src.write_bytes(b"weights")
    assert jobs.get_model(src.as_uri(), here) == here and here.read_bytes() == b"weights"   # file:// stands for the web
    celium.parent.mkdir(parents=True); celium.write_bytes(b"other")
    assert jobs.find_model() == here and jobs.find_model(str(celium)) == celium


def run_cam(tmp_path, *args):
    """cam.py in a clean home: no ~/home-repo, no celium tools, no celium event folder."""
    import os, subprocess
    env = {k: v for k, v in os.environ.items() if not k.startswith("CELIUM")}
    env.update(USERPROFILE=str(tmp_path), HOME=str(tmp_path), CELIUM_CAM_OUT=str(tmp_path / "out"))
    return subprocess.Popen([sys.executable, "-I", str(REPO / "cam.py"), *args], env=env, cwd=tmp_path,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def test_without_celium_and_without_model_it_says_what_to_do(tmp_path):
    out = run_cam(tmp_path).communicate(timeout=60)[0]
    assert "No detection model found" in out and "--get-model" in out


@pytest.mark.skipif(MODEL is None, reason="no yolo11n.pt on this machine")
def test_without_celium_the_service_runs(tmp_path):
    """No celium on the machine: the page serves, /api/cell says 503 (no board on COM99), no bus file appears."""
    import json, socket, time, urllib.error, urllib.request
    pytest.importorskip("ultralytics")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]
    p = run_cam(tmp_path, "--model", str(MODEL), "--port", "COM99", "--http", str(port))
    try:
        for _ in range(120):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/cell", timeout=2)
            except urllib.error.HTTPError as e:
                assert e.code == 503 and json.load(e)["error"] == "not connected"
                break
            except OSError:
                assert p.poll() is None, p.stdout.read()
                time.sleep(1)
        else:
            pytest.fail("the page did not answer")
        state = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=5))
        assert state["connected"] is False and state["detect"]["model"] == MODEL.name
        assert not (tmp_path / "celium").exists()                                      # the bus wrote nothing
    finally:   # a venv python.exe on Windows is a launcher with a child: stop the whole tree
        import subprocess
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
        p.kill()


@pytest.mark.skipif(MODEL is None, reason="no yolo11n.pt on this machine")
def test_detector_finds_people_in_the_ultralytics_sample():
    pytest.importorskip("ultralytics")
    import ultralytics
    det = jobs.Detector(MODEL)
    dets, size = det(Path(ultralytics.__file__).parent / "assets" / "bus.jpg")   # public sample image of the package
    labels = [d["label"] for d in dets]
    assert size == [810, 1080] and labels.count("person") >= 3 and "bus" in labels
