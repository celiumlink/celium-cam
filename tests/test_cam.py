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


MODEL = Path.home() / "home-repo" / "out" / "look" / "models" / "yolo11n.pt"


@pytest.mark.skipif(not MODEL.exists(), reason="yolo11n.pt not on this machine")
def test_detector_finds_people_in_the_ultralytics_sample():
    pytest.importorskip("ultralytics")
    import ultralytics
    det = jobs.Detector(MODEL)
    dets, size = det(Path(ultralytics.__file__).parent / "assets" / "bus.jpg")   # public sample image of the package
    labels = [d["label"] for d in dets]
    assert size == [810, 1080] and labels.count("person") >= 3 and "bus" in labels
