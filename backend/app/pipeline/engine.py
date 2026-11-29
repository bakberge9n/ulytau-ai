from __future__ import annotations
import time, os, logging
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from .detector import VehicleDetector
from .tracker import IoUTracker
from .alpr import PlateRecognizer
from .temporal import TemporalVoter
from .confidence import route, Gate
from .zones import ZoneSet, Zone
from .kz_plate import is_valid_kz
from ..logic.yellow_line import TrackState, update_track, VState
from ..logic.parking import calc_fee
from ..learning import active_learning
from .. import db, config
from ..notify import channels

logger = logging.getLogger(__name__)

@dataclass
class EngineStats:
    frames: int = 0
    vehicles_seen: int = 0
    plates_read: int = 0

class VisionEngine:
    def __init__(self, camera_id: str, role: str, zoneset: ZoneSet,
                 frames_dir: str | os.PathLike | None = None,
                 detector: VehicleDetector | None = None,
                 recognizer: PlateRecognizer | None = None):
        self.camera_id = camera_id
        self.role = role
        self.zoneset = zoneset
        self.frames_dir = os.fspath(frames_dir if frames_dir is not None else config.frames_path())
        os.makedirs(self.frames_dir, exist_ok=True)
        self.detector = detector or VehicleDetector(
            conf=config.get("recognition.vehicle_conf", 0.35))
        self.recognizer = recognizer or PlateRecognizer()
        self.tracker = IoUTracker()
        self.voter = TemporalVoter()
        self.stats = EngineStats()
        self._vstates: dict[int, TrackState] = {}
        self._parking_open: dict[int, dict] = {}
        self._violation_rows: dict[int, int] = {}
        self._last_seen: dict[int, float] = {}
        self._last_plate: dict[int, tuple] = {}

    def _save_frame(self, frame, tag: str) -> str:
        path = Path(self.frames_dir) / f"{self.camera_id}_{tag}_{uuid4().hex}.jpg"
        try:
            import cv2
            if not cv2.imwrite(str(path), frame):
                raise OSError("OpenCV did not write the frame")
            if not path.is_file() or path.stat().st_size == 0:
                raise OSError("The saved frame is missing or empty")
        except Exception:
            logger.warning("Could not save evidence frame %s", path, exc_info=True)
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.warning("Could not remove incomplete evidence frame %s", path)
            return ""
        return str(path)

    def _frame_wh(self, frame):
        try:
            h, w = frame.shape[:2]
            return w, h
        except Exception:
            return 1920, 1080

    def process(self, frame, t: float | None = None) -> list[dict]:
        t = time.time() if t is None else t
        self.stats.frames += 1
        W, H = self._frame_wh(frame)

        detections = self.detector.detect(frame) if frame is not None else []
        boxes = [d.xyxy for d in detections]
        tracks = self.tracker.update(boxes)
        events: list[dict] = []

        active_ids = {tid for tid, _ in tracks}
        for track_id, box in tracks:
            self.stats.vehicles_seen += 1
            self._last_seen[track_id] = t
            cx = (box[0] + box[2]) / 2
            cy_bottom = box[3]
            nx, ny = cx / W, cy_bottom / H

            if frame is not None:
                crop = self._crop(frame, box)
                reading = self.recognizer.read(crop)
                if reading.text:
                    self.stats.plates_read += 1
                self.voter.observe(track_id, reading.text, reading.conf, reading.char_confs)
            plate, conf, nvotes = self.voter.result(track_id)
            valid = is_valid_kz(plate) if plate else False
            decision = route(conf, valid,
                             auto_thr=config.get("recognition.auto_gate", 0.85),
                             low_thr=config.get("recognition.review_gate", 0.55))

            trk = self.tracker.get(track_id)
            stationary = (trk.displacement() < config.get("yellow_line.motion_px_threshold", 6)
                          if trk else True)

            self._last_plate[track_id] = (plate, conf)
            if self.role == "yellow_line":
                events += self._handle_yellow(track_id, nx, ny, stationary, t, frame,
                                              plate, conf, decision)
            else:
                events += self._handle_parking(track_id, nx, ny, t, frame, plate, conf)

        if self.role == "parking":
            events += self._close_lost_parkings(active_ids, t)
        return events

    def _close_lost_parkings(self, active_ids, t) -> list[dict]:
        out = []
        for track_id in list(self._parking_open):
            if track_id in active_ids:
                continue
            last_t = self._last_seen.get(track_id, t)
            if t - last_t < 2.0:
                continue
            rec = self._parking_open.pop(track_id)
            plate, conf = self._last_plate.get(track_id, (None, 0.0))
            factor = config.get("parking.accelerated_time_factor", 1)
            total = (last_t - rec["enter_t"]) * factor
            fee = calc_fee(total, free_min=config.get("parking.free_minutes", 15),
                           tariff=config.get("parking.tariff_per_hour", 100))
            pid = db.insert("parkings", {
                "plate": plate or "", "plate_valid": int(is_valid_kz(plate or "")), "conf": conf,
                "camera_id": self.camera_id, "zone": rec["zone"],
                "enter_t": rec["enter_t"], "exit_t": last_t, "duration_sec": total,
                "paid_min": fee.paid_minutes, "amount": fee.amount,
                "shot_in": rec["shot_in"], "shot_out": rec["shot_in"],
                "sent": 1, "hour": int(rec["enter_t"] // 3600) % 24, "created_at": t})
            self._notify_parking(pid, plate, fee.amount, total)
            out.append({"type": "exit", "id": pid, "amount": fee.amount})
        return out

    def _crop(self, frame, box):
        try:
            x1, y1, x2, y2 = (int(v) for v in box)
            return frame[max(0, y1):y2, max(0, x1):x2]
        except Exception:
            return frame

    def _handle_yellow(self, track_id, nx, ny, stationary, t, frame, plate, conf, decision):
        zone = self.zoneset.which(self.camera_id, nx, ny, kind="forbidden")
        ts = self._vstates.setdefault(track_id, TrackState(track_id=track_id))
        evs = update_track(ts, in_zone=zone is not None, stationary=stationary, t=t,
                           thr_n=config.get("yellow_line.threshold_n_sec", 120),
                           cure=config.get("yellow_line.cure_sec", 60))
        out = []
        for e in evs:
            if e["type"] == "detected":
                shot = self._save_frame(frame, f"detect_{track_id}") if frame is not None else ""
                vid = db.insert("violations", {
                    "plate": plate or "", "plate_valid": int(is_valid_kz(plate or "")), "conf": conf,
                    "gate": decision.gate.value, "status": "detected",
                    "camera_id": self.camera_id, "zone": zone.name if zone else "",
                    "address": self._address(), "detected_t": t, "fixed_t": None,
                    "cleared_t": None, "shot_detect": shot, "shot_fix": None,
                    "hour": int(t // 3600) % 24, "created_at": t})
                self._violation_rows[track_id] = vid
                if decision.needs_training_sample:
                    active_learning.register_candidate("violations", vid, plate, conf, shot)
                out.append({"type": "detected", "id": vid, "plate": plate})
            elif e["type"] == "cured":
                vid = self._violation_rows.get(track_id)
                if vid:
                    db.update("violations", vid, {"status": "cured", "cleared_t": t})
                    out.append({"type": "cured", "id": vid})
            elif e["type"] == "fixed":
                vid = self._violation_rows.get(track_id)
                shot = self._save_frame(frame, f"fix_{track_id}") if frame is not None else ""
                if vid:
                    db.update("violations", vid, {
                        "status": "fixed", "fixed_t": t, "shot_fix": shot,
                        "plate": plate or "", "plate_valid": int(is_valid_kz(plate or "")),
                        "conf": conf, "gate": decision.gate.value,
                    })
                    self._notify_violation(vid, plate, t, shot)
                    out.append({"type": "fixed", "id": vid, "plate": plate})
        return out

    def _handle_parking(self, track_id, nx, ny, t, frame, plate, conf):
        zone = self.zoneset.which(self.camera_id, nx, ny, kind="paid")
        out = []
        open_rec = self._parking_open.get(track_id)
        if zone is not None and open_rec is None:
            shot = self._save_frame(frame, f"in_{track_id}") if frame is not None else ""
            self._parking_open[track_id] = {"enter_t": t, "shot_in": shot, "zone": zone.name}
            out.append({"type": "enter", "track_id": track_id, "t": t})
        elif zone is None and open_rec is not None:
            factor = config.get("parking.accelerated_time_factor", 1)
            total = (t - open_rec["enter_t"]) * factor
            fee = calc_fee(total, free_min=config.get("parking.free_minutes", 15),
                           tariff=config.get("parking.tariff_per_hour", 100))
            shot_out = self._save_frame(frame, f"out_{track_id}") if frame is not None else ""
            pid = db.insert("parkings", {
                "plate": plate or "", "plate_valid": int(is_valid_kz(plate or "")), "conf": conf,
                "camera_id": self.camera_id, "zone": open_rec["zone"],
                "enter_t": open_rec["enter_t"], "exit_t": t, "duration_sec": total,
                "paid_min": fee.paid_minutes, "amount": fee.amount,
                "shot_in": open_rec["shot_in"], "shot_out": shot_out,
                "sent": 1, "hour": int(open_rec["enter_t"] // 3600) % 24, "created_at": t})
            self._notify_parking(pid, plate, fee.amount, total)
            self._parking_open.pop(track_id, None)
            out.append({"type": "exit", "id": pid, "amount": fee.amount})
        return out

    def _notify_violation(self, vid, plate, t, shot):
        txt = (f"⚠ Нарушение жёлтой линии\nГРНЗ: {plate or 'номер не распознан'}\n"
               f"Камера: {self.camera_id} · {self._address()}\n"
               f"Карточка: /violations/{vid}")
        channels.send_telegram(txt, shot)
        channels.send_email("Нарушение жёлтой линии", txt, shot)

    def _notify_parking(self, pid, plate, amount, total):
        from ..logic.parking import fmt_duration
        txt = (f"🅿 Запись о платной парковке\nГРНЗ: {plate or 'номер не распознан'}\n"
               f"Длительность: {fmt_duration(total)}\nК оплате: {amount} ₸\n"
               f"Запись: /parkings/{pid}")
        channels.send_telegram(txt)
        channels.send_email("Платная парковка", txt)

    def _address(self) -> str:
        for cam in config.get("cameras", []):
            if cam.get("id") == self.camera_id:
                return cam.get("address", "")
        return ""
