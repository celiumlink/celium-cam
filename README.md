# celium cam: camera node with object detection on the PC

A Seeed Studio XIAO ESP32S3 Sense takes pictures and sends them to celium. The PC finds the objects in the pictures with
YOLO and shows them on a local page. The node runs no model and calls nothing; celium pulls the pictures. No picture
leaves the PC.

## Install (any PC, celium not needed)

```powershell
python -m pip install -r requirements.txt
python cam.py --get-model
```

The first command installs Ultralytics and pyserial (about 1 GB with torch). The second command downloads
`yolo11n.pt` once (5.6 MB, AGPL-3.0) into `models/`. After that, nothing is downloaded. Without celium, the event
bus and the monitor card are off; the camera, the detection and the page work the same.

## Start

1. Plug in the XIAO (USB-C).
2. Run `start-cam.cmd` (or `python cam.py`).
3. Open http://127.0.0.1:8771.

| Option | Meaning |
|---|---|
| `--port COM7` | COM port. Default: the first Espressif USB device (VID 303A). |
| `--wifi HOST` | Wi-Fi strategy (firmware env `wifi`). |
| `--res VGA --q 12 --fps 5` | Start settings. The page changes them while the node runs. |
| `--model PATH` | Detection model. Default: `models/yolo11n.pt`, else celium's copy in `~/home-repo/out/look/models/`. |
| `--get-model` | Download `yolo11n.pt` into `models/`, then stop. |
| `--http 8771` | Port of the page (127.0.0.1 only). |
| `CELIUM_CAM_OUT` | Output folder. Default: `out/cam` in this repo (git ignores it). |
| `CELIUM_TOOLS` | Folder with `celium_events.py` (the event bus). Default: `~/home-repo/tools`. Without it, no bus. |
| `CELIUM_CAM_FRAMES_MB` | Disk limit for the analysed frames (default 300). |

## Firmware

PlatformIO project in `firmware/`. It uses no extra libraries.

```powershell
cd firmware
pio run -e usb -t upload --upload-port COM7
```

For Wi-Fi: copy `include/wifi_config.example.h` to `include/wifi_config.h` (git ignores it), fill it in, then run
`pio run -e wifi -t upload`. The node then serves `/hello`, `/state`, `/frame` and `/cmd` on port 80.

Before you flash, make sure that the port is the XIAO. Use `esptool.py --port COMx flash_id`; it must show `ESP32-S3`
and 8 MB flash. The SMA reader is a classic ESP32: do not flash it.

## Parts

| File | Job |
|---|---|
| `firmware/src/transport.h` | Transport strategies on the node: `UsbTransport` (packets on USB CDC), `WifiTransport` (HTTP). One interface. |
| `firmware/src/main.cpp` | Camera (OV2640 / OV3660 / OV5640), commands, heartbeat (stops after 10 s with no command). |
| `transport.py` | The same two strategies on the PC. |
| `jobs.py` | Detection jobs: SQLite queue + worker, built like celium-solar `store.py` / `worker.py`. |
| `cam.py` | One process: reader thread, worker thread, page server, event bus, identity card. |
| `page.html` | Live picture with boxes, labels and scores; node state; controls; identity card. |

USB packet: `CEL1` · type (`J` JSON, `F` frame) · length u32 · CRC-32 u32 · payload. Frame payload: seq u32, ms u32,
width u16, height u16, JPEG. The PC sends one JSON command per line: `hello`, `start`, `stop`, `ping`,
`set` (`res`, `q`, `fps`).

## celium compliance

- **Identity card**: `out/cam/cells/<node>/node.tsv` (key/value, the same form as the plug-in cells) and `/api/cell`.
  The node id comes from the chip MAC (`cam-d321c8`).
- **Monitor plug-in**: the monitor (`tools/celium_plugins.py`) reads `/api/cell` every 3 s from each service in
  `CELIUM_SERVICE_CELLS` (default http://127.0.0.1:8771). `/api/cell` answers 200 only while the board is connected,
  else 503. The card has `id`, `label`, `kind`, `port`, `capabilities`, `url`, `made` and more. The monitor emits
  `plugin.connect` / `plugin.disconnect` for the cam (with `cell_type` and `url`); the cam service does not.
- **Lineage**: a job is one frame. Its name is the SHA-256 of the JPEG. The done row holds the frame SHA-256, the PC
  time, the node id, the device seq and time, the transport, the model file and its SHA-256, the threshold and the
  boxes. The frame file is in `out/cam/frames/<sha[:2]>/<sha>.jpg`. Skipped frames are deleted, because nothing comes
  from them.
- **Event bus** (`tools/celium_events.py`, ids and counts only): `cam.detect.change` (frame id, counts by label, only when the scene changes),
  `cam.minute` (frames, analysed, skipped, ms), `cam.cmd`.
- **Harness**: the device calls no model and no host. The PC runs the model. The page binds to 127.0.0.1 and refuses
  other `Host` and `Origin` headers.

## Limits

- Wi-Fi strategy: compiled, not flashed or tested. The pictures go over the LAN without encryption.
- The monitor side of the plug-in card is in home-repo (`tools/celium_plugins.py`, `celium_monitor.html`),
  not committed yet.
- Run one copy only. The venv `python.exe` is a launcher: stop its `python3.11.exe` child too, or COM7 stays busy.
- Model: `yolo11n.pt` (Ultralytics, AGPL-3.0, COCO 80 classes, 5.6 MB).
