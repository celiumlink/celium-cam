"""Detection jobs: the queue between the camera reader and the detection worker.

Built like the job queue of celium-solar (store.py + worker.py): one SQLite row per job, keyed by name; the states are
queued -> run -> done | error; the worker claims a job, reports progress with update(), stores the result JSON in the row.
Here a job is one camera frame. Its name is the SHA-256 of the JPEG, so the same picture is analysed once.
Changes for a live camera: claim() takes the newest frame and marks older waiting frames "skipped" (their files are
deleted: nothing was derived from them). A done row keeps its lineage: frame SHA-256, PC time, node id, device seq and
time, the model file and its SHA-256. The model runs only here, on the PC.
"""
import hashlib
import json
import os
import sqlite3
import threading
import time
import traceback
from pathlib import Path

OUT = Path(os.environ.get("CELIUM_CAM_OUT") or Path(__file__).resolve().parent / "out" / "cam")
DB = OUT / "jobs.sqlite"
FRAMES = OUT / "frames"
KEEP_S = 24 * 3600                    # job rows stay one day
FRAMES_MB = int(os.environ.get("CELIUM_CAM_FRAMES_MB") or 300)   # analysed frames on disk, oldest go first
STALE = 60
_LOCK = threading.Lock()


def db():
    OUT.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB, timeout=30, isolation_level=None, check_same_thread=False)
    c.execute("PRAGMA journal_mode=WAL")
    return c


def q(sql, args=()):
    with _LOCK:
        c = db()
        try:
            cur = c.execute(sql, args)
            if cur.description is None:
                return []
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]
        finally:
            c.close()


def init():
    q("CREATE TABLE IF NOT EXISTS jobs (name TEXT PRIMARY KEY, cfg TEXT, state TEXT, text TEXT, frac REAL, "
      "created REAL, updated REAL, data TEXT)")
    q("CREATE INDEX IF NOT EXISTS jobs_state ON jobs (state, created)")


def frame_path(sha):
    return FRAMES / sha[:2] / f"{sha}.jpg"


def add(jpg, cfg):
    """Store the frame (content-addressed) and queue one detection job. Returns the job name (frame SHA-256)."""
    sha = hashlib.sha256(jpg).hexdigest()
    p = frame_path(sha)
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(jpg)
    t = time.time()
    q("INSERT INTO jobs (name, cfg, state, text, frac, created, updated) VALUES (?, ?, 'queued', '', NULL, ?, ?) "
      "ON CONFLICT (name) DO NOTHING", (sha, json.dumps(dict(cfg, frame=sha, bytes=len(jpg))), t, t))
    return sha


def get(name):
    r = q("SELECT name, state, text, frac, created, data FROM jobs WHERE name = ?", (name,))
    if not r:
        return None
    j = r[0]
    j["data"] = json.loads(j["data"]) if j["data"] else None
    return j


def claim():
    """Take the newest waiting frame; older waiting frames are skipped (live view: only the present counts)."""
    t = time.time()
    with _LOCK:
        c = db()
        try:
            c.execute("BEGIN IMMEDIATE")
            r = c.execute("SELECT name, cfg FROM jobs WHERE state = 'queued' OR (state = 'run' AND updated < ?) "
                          "ORDER BY created DESC LIMIT 1", (t - STALE,)).fetchone()
            if not r:
                c.execute("COMMIT")
                return None, []
            c.execute("UPDATE jobs SET state = 'run', text = 'Start', updated = ? WHERE name = ?", (t, r[0]))
            old = [x[0] for x in c.execute("SELECT name FROM jobs WHERE state = 'queued' AND name != ?", (r[0],))]
            c.execute("UPDATE jobs SET state = 'skipped', text = 'A newer frame came first', updated = ? "
                      "WHERE state = 'queued' AND name != ?", (t, r[0]))
            c.execute("COMMIT")
        finally:
            c.close()
    for n in old:
        try:
            frame_path(n).unlink()
        except OSError:
            pass
    return {"name": r[0], "cfg": json.loads(r[1])}, old


def update(name, **kw):
    kw["updated"] = time.time()
    if "data" in kw:
        kw["data"] = json.dumps(kw["data"])
    q("UPDATE jobs SET %s WHERE name = ?" % ", ".join(k + " = ?" for k in kw), (*kw.values(), name))


def latest():
    r = q("SELECT name FROM jobs WHERE state = 'done' ORDER BY created DESC LIMIT 1")
    return get(r[0]["name"]) if r else None


def counts():
    return {r["state"]: r["n"] for r in q("SELECT state, COUNT(*) AS n FROM jobs GROUP BY state")}


def forget():
    """Delete old rows, and the oldest frame files when the folder is over FRAMES_MB."""
    q("DELETE FROM jobs WHERE updated < ? OR (state = 'skipped' AND updated < ?)", (time.time() - KEEP_S, time.time() - 300))
    files = sorted((p.stat().st_mtime, p.stat().st_size, p) for p in FRAMES.glob("*/*.jpg")) if FRAMES.exists() else []
    total = sum(s for _, s, _ in files)
    for _, s, p in files:
        if total <= FRAMES_MB << 20:
            break
        p.unlink(missing_ok=True)
        total -= s


HERE = Path(__file__).resolve().parent
MODEL_NAME = "yolo11n.pt"
MODEL_URL = "https://github.com/ultralytics/assets/releases/download/v8.3.0/yolo11n.pt"   # 5.6 MB, AGPL-3.0, COCO 80 classes
MODEL_PLACES = (HERE / "models" / MODEL_NAME,                                             # this repo (git ignores it)
                Path.home() / "home-repo" / "out" / "look" / "models" / MODEL_NAME)        # celium's PC


def find_model(given=None):
    """The model file: the given path, else models/yolo11n.pt here, else celium's copy. None when there is none."""
    if given:
        return Path(given) if Path(given).is_file() else None
    return next((p for p in MODEL_PLACES if p.is_file()), None)


def get_model(url=MODEL_URL, dest=MODEL_PLACES[0]):
    """Download the model once into models/. Only on an explicit command (cam.py --get-model)."""
    import urllib.request
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part")
    with urllib.request.urlopen(url, timeout=60) as r, open(tmp, "wb") as f:
        while chunk := r.read(1 << 16):
            f.write(chunk)
    tmp.replace(dest)
    return dest


class Detector:
    """YOLO on the PC, from a local file. Ultralytics runs offline: it downloads nothing by itself."""

    def __init__(self, model, conf=0.35, imgsz=640):
        os.environ.setdefault("YOLO_OFFLINE", "1")
        from ultralytics import YOLO
        self.path, self.conf, self.imgsz = Path(model), conf, imgsz
        self.sha = hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.model = YOLO(str(self.path))
        self.names = self.model.names

    def __call__(self, jpg_path):
        r = self.model.predict(str(jpg_path), conf=self.conf, imgsz=self.imgsz, verbose=False)[0]
        out = []
        for box, c, s in zip(r.boxes.xyxy.tolist(), r.boxes.cls.tolist(), r.boxes.conf.tolist()):
            out.append({"label": self.names[int(c)], "score": round(s, 3), "box": [round(v, 1) for v in box]})
        return out, list(r.orig_shape[::-1])


class Worker(threading.Thread):
    """Claims jobs and runs the detector (like worker.py of celium-solar, as a thread of the one PC process)."""

    def __init__(self, detector, on_done=None):
        super().__init__(daemon=True, name="celium-cam-worker")
        self.det, self.on_done, self.ms, self.done, self.skipped = detector, on_done, 0.0, 0, 0
        self.enabled = True

    def one(self, j):
        name = j["name"]
        t0 = time.perf_counter()
        try:
            dets, size = self.det(frame_path(name))
            ms = round((time.perf_counter() - t0) * 1000)
            data = dict(j["cfg"], size=size, dets=dets, ms=ms, model=self.det.path.name, model_sha256=self.det.sha,
                        conf=self.det.conf, made=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
            update(name, state="done", text="Done", frac=1, data=data)
            self.ms = ms if not self.done else 0.8 * self.ms + 0.2 * ms
            self.done += 1
            if self.on_done:
                self.on_done(data)
        except Exception as e:
            traceback.print_exc()
            update(name, state="error", text=type(e).__name__)

    def run(self):
        last = 0
        while True:
            try:
                if time.time() - last > 60:
                    last = time.time(); forget()
                j, old = claim() if self.enabled else (None, [])
                self.skipped += len(old)
            except Exception:
                traceback.print_exc(); j = None
            if j:
                self.one(j)
            else:
                time.sleep(0.02)
