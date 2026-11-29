from __future__ import annotations
import argparse, time, sys

from backend.app.pipeline.engine import VisionEngine
from backend.app.pipeline.zones import ZoneSet, Zone
from backend.app import config

def build_zoneset() -> ZoneSet:
    zs = [Zone(z["id"], z["name"], z["kind"], z["polygon"], z["camera_id"])
          for z in config.get("zones", [])]
    return ZoneSet(zones=zs)

def run(camera_id: str, source: str, role: str, accel: float = 1.0):
    try:
        import cv2
    except Exception:
        print("OpenCV не установлен — установите requirements.txt", file=sys.stderr)
        sys.exit(1)

    engine = VisionEngine(camera_id, role, build_zoneset())
    cam_cfg = next((c for c in config.get("cameras", []) if c["id"] == camera_id), {})
    fps_process = cam_cfg.get("fps_process", 5)

    cap = cv2.VideoCapture(source)
    if not cap.isOpened():
        print(f"Не удалось открыть поток: {source}", file=sys.stderr)
        sys.exit(2)

    src_fps = cap.get(cv2.CAP_PROP_FPS) or 25
    step = max(1, int(src_fps / fps_process))
    print(f"[{camera_id}] role={role} src_fps={src_fps:.0f} process={fps_process}fps accel={accel}x "
          f"detector={'ON' if engine.detector.available else 'OFF'} "
          f"alpr={'ON' if engine.recognizer.available else 'OFF'}")

    idx, start = 0, time.time()
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        idx += 1
        if idx % step:
            continue
        virtual_t = (time.time() - start) * accel
        events = engine.process(frame, t=virtual_t)
        for e in events:
            print(f"[{camera_id}] {e}")
    cap.release()
    print(f"[{camera_id}] поток завершён. Кадров: {engine.stats.frames}, "
          f"ТС: {engine.stats.vehicles_seen}, номеров: {engine.stats.plates_read}")

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--camera", required=True)
    ap.add_argument("--source", required=True, help="RTSP URL или путь к видеофайлу")
    ap.add_argument("--role", choices=["yellow_line", "parking"], required=True)
    ap.add_argument("--accel", type=float, default=1.0)
    a = ap.parse_args()
    run(a.camera, a.source, a.role, a.accel)
