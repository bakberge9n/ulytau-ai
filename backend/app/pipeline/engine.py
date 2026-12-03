from __future__ import annotations
import time, os, logging, json, math
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from .detector import VehicleDetector
from .tracker import IoUTracker, iou
from .alpr import PlateRecognizer, PlateReading
from .temporal import TemporalVoter
from .confidence import route, Gate
from .zones import ZoneSet, Zone
from .kz_plate import parse_plate
from ..logic.yellow_line import TrackState, update_track, VState
from ..logic.parking import calc_fee
from ..learning import active_learning
from .. import db, config, evidence
from ..notify import outbox

logger = logging.getLogger(__name__)


def _is_exact_plate(raw: str | None) -> bool:
    """Event/identity decisions never silently repair an OCR observation."""
    return parse_plate(raw, allow_ocr_correction=False).valid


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
        camera = next((item for item in config.raw_settings().get("cameras", []) if item["id"] == camera_id), {})
        self._yellow_override = camera.get("yellow_policy", {}) if role == "yellow_line" else {}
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
        # A billable entry requires this track to have been visibly outside.
        # This continuity marker is deliberately not persisted across restarts.
        self._parking_outside: dict[int, float] = {}
        self._violation_rows: dict[int, int] = {}
        self._zone_visits: dict[int, tuple[int, str, bool]] = {}
        self._visit_frame_t = None
        self._visit_frame_path = None
        self._last_seen: dict[int, float] = {}
        self._last_plate: dict[int, tuple] = {}
        self._boxes: dict[int, tuple] = {}
        self._zone_ids: dict[int, str] = {}
        self._outside_since: dict[int, float] = {}
        self._guard_bindings: dict[int, set[int]] = {}
        self._identity_candidates: dict[int, tuple[str, int]] = {}
        self._guards: dict[int, dict] = {}
        self._last_process_t: float | None = None
        self._guards_checked_t: float | None = None
        if role not in {"yellow_line", "parking"}:
            raise ValueError("Unknown camera role")
        if role == "yellow_line":
            with db.conn() as connection:
                connection.execute("UPDATE zone_visits SET state='interrupted', interruption_reason='worker_restarted' "
                                   "WHERE camera_id=? AND state='observing'", (camera_id,))
            self._reconcile_legacy_guards()
            self._refresh_guards(startup=True)
        else:
            db.conn().execute(
                "UPDATE parkings SET status='review', review_reason='worker_restarted' "
                "WHERE camera_id=? AND status='open'", (camera_id,))
            db.conn().commit()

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

    def _reconcile_legacy_guards(self):
        """Older versions did not persist occupancy. Require review of unknown
        occupancy rather than duplicate their unresolved records on restart.
        A released guard remains in the DB, so it is not reconstructed here.
        """
        rows = db.query(
            "SELECT v.* FROM violations v LEFT JOIN episode_guards g ON g.violation_id=v.id "
            "WHERE v.camera_id=? AND v.status IN ('detected','fixed','review') "
            "AND v.cleared_t IS NULL AND v.departed_t IS NULL AND g.id IS NULL LIMIT 1025", (self.camera_id,))
        if len(rows) > 1024:
            raise RuntimeError("Too many legacy unresolved episodes; operator review required")
        for row in rows:
            zone = next((z for z in self.zoneset.zones
                         if z.camera_id == self.camera_id and z.name == row["zone"]), None)
            if zone:
                xs, ys = zip(*zone.polygon)
                box = (min(xs), min(ys), max(xs), max(ys))
            else:
                box = (0, 0, 1, 1)
            db.insert("episode_guards", {
                "camera_id": self.camera_id, "zone_id": "legacy:" + zone.id if zone else "legacy:*",
                "plate": row["plate"] if _is_exact_plate(row["plate"] or "") else "",
                "box": json.dumps(box), "violation_id": row["id"],
                "updated_t": row["fixed_t"] or row["detected_t"] or 0})

    def _refresh_guards(self, *, startup=False, t=None):
        rows = db.query(
            "SELECT g.*, v.status FROM episode_guards g "
            "JOIN violations v ON v.id=g.violation_id WHERE g.camera_id=? "
            "AND g.released_t IS NULL AND v.status NOT IN ('cured','dismissed') LIMIT 1025",
            (self.camera_id,))
        if len(rows) > 1024:
            raise RuntimeError("Too many unresolved episodes; operator review required")
        self._guards = {}
        for row in rows:
            parsed = parse_plate(row["plate"], allow_ocr_correction=False)
            # Guards written by earlier versions may contain a repaired raw
            # candidate or different spacing. Unknown identity must keep its
            # occupancy guard; it cannot prove that an arriving car is new.
            self._guards[row["id"]] = dict(
                row, plate=parsed.normalized if parsed.valid else "",
                box=tuple(json.loads(row["box"])))
        if startup:
            for guard in self._guards.values():
                if guard["status"] == "detected":
                    db.conn().execute(
                        "UPDATE violations SET status='review', gate='review', review_reason=? "
                        "WHERE id=? AND status='detected'", ("worker_restarted", guard["violation_id"]))
                    db.conn().commit()
                    guard["status"] = "review"
        active_violation_ids = {g["violation_id"] for g in self._guards.values()}
        for track_id, violation_id in list(self._violation_rows.items()):
            if violation_id not in active_violation_ids:
                # An operator released/dismissed this occurrence. Start a new
                # full dwell; never overwrite the operator's old row.
                self._violation_rows.pop(track_id, None)
                self._vstates[track_id] = TrackState(track_id=track_id)
        self._guards_checked_t = t

    def _insert_detection(self, track_id, data, zone, plate, t):
        guard_data = {"camera_id": self.camera_id, "zone_id": zone.id,
                      "plate": plate if _is_exact_plate(plate or "") else "",
                      "box": json.dumps(self._boxes[track_id]), "updated_t": t}
        connection = db.conn()
        # A crash or failed guard write must not leave a new unguarded card.
        with connection:
            keys = ",".join(data)
            marks = ",".join("?" for _ in data)
            violation_id = connection.execute(
                f"INSERT INTO violations({keys}) VALUES({marks})", list(data.values())).lastrowid
            guard_data["violation_id"] = violation_id
            keys = ",".join(guard_data)
            marks = ",".join("?" for _ in guard_data)
            guard_id = connection.execute(
                f"INSERT INTO episode_guards({keys}) VALUES({marks})", list(guard_data.values())).lastrowid
            visit = self._zone_visits.get(track_id)
            if visit:
                connection.execute("UPDATE zone_visits SET violation_id=? WHERE id=? AND violation_id IS NULL",
                                   (violation_id, visit[0]))
        self._guards[guard_id] = dict(guard_data, id=guard_id, box=self._boxes[track_id], status="detected")
        return violation_id

    def _update_guard(self, track_id, t):
        violation_id = self._violation_rows.get(track_id)
        for guard in self._guards.values():
            if guard["violation_id"] == violation_id:
                box = self._boxes.get(track_id, guard["box"])
                plate, confidence = self._last_plate.get(track_id, (guard["plate"], 0))
                # An unknown late reading must not erase an established identity.
                plate = plate if _is_exact_plate(plate or "") and confidence >= .85 else guard["plate"]
                db.update("episode_guards", guard["id"], {
                    "box": json.dumps(box), "plate": plate, "updated_t": t})
                guard.update(box=box, plate=plate, updated_t=t)

    def _release_guard(self, guard_id, t):
        db.conn().execute("UPDATE episode_guards SET released_t=? WHERE id=?", (t, guard_id))
        db.conn().commit()
        self._guards.pop(guard_id, None)
        for bound in self._guard_bindings.values():
            bound.discard(guard_id)

    def _mark_review(self, track_id, reason, t):
        ts = self._vstates.get(track_id)
        violation_id = self._violation_rows.get(track_id)
        if ts and ts.state in (VState.DETECTED, VState.FIXED, VState.REVIEW) and violation_id:
            changed = db.conn().execute(
                "UPDATE violations SET status='review', gate='review', review_reason=? "
                "WHERE id=? AND status='detected'", (reason, violation_id)).rowcount
            db.conn().commit()
            ts.state = VState.REVIEW
            self._update_guard(track_id, t)
            if changed:
                return [{"type": "review", "id": violation_id, "reason": reason}]
        return []

    def _interrupt_track(self, track_id, reason, t):
        out = self._mark_review(track_id, reason, t)
        self._update_guard(track_id, t)
        self._finish_zone_visit(track_id, reason=reason)
        if track_id in self._parking_open:
            rec = self._parking_open.pop(track_id)
            changed = db.conn().execute(
                "UPDATE parkings SET status='review', review_reason=? "
                "WHERE id=? AND status='open'", (reason, rec["id"])).rowcount
            db.conn().commit()
            if changed:
                out.append({"type": "review", "table": "parkings", "id": rec["id"], "reason": reason})
        for mapping in (self._vstates, self._violation_rows, self._last_seen,
                        self._last_plate, self._boxes, self._zone_ids,
                        self._outside_since, self._parking_outside,
                        self._guard_bindings, self._identity_candidates):
            mapping.pop(track_id, None)
        self.voter.drop(track_id)
        return out

    def invalidate(self, reason: str, t: float | None = None) -> list[dict]:
        """End continuity; absence is neither a departure nor proof of dwelling."""
        timestamp = t if t is not None else self._last_process_t
        timestamp = time.time() if timestamp is None else timestamp
        events = []
        for track_id in list(self._last_seen):
            events += self._interrupt_track(track_id, reason, timestamp)
        self.tracker.reset()
        self._last_process_t = None
        return events

    def _blocked_by_guard(self, track_id, box, zone, plate, conf, nvotes, t):
        bound = self._guard_bindings.setdefault(track_id, set())
        bound.intersection_update(self._guards)
        known = bool(plate and _is_exact_plate(plate) and conf >= .85 and nvotes >= 3)
        for guard_id, guard in self._guards.items():
            if self._violation_rows.get(track_id) == guard["violation_id"]:
                continue
            if known and guard["plate"] and guard["plate"] != plate:
                bound.discard(guard_id)
                continue
            same_plate = known and guard["plate"] == plate
            legacy_zone = guard["zone_id"].startswith("legacy:") and zone is not None and (
                guard["zone_id"] == "legacy:*" or guard["zone_id"] == "legacy:" + zone.id)
            same_place = legacy_zone or iou(box, guard["box"]) >= .15
            # Spatial overlap establishes a binding inside the monitored zone.
            if same_plate or (zone is not None and same_place):
                bound.add(guard_id)
        if not bound:
            return False
        # A previously ambiguous occurrence does not become a fresh automatic
        # event. Retain its guard until a visible departure or admin decision.
        owners = self._violation_rows.values()
        releasable = {guard_id for guard_id in bound
                      if zone is None and self._guards[guard_id]['violation_id'] not in owners}
        if releasable:
            since = self._outside_since.setdefault(track_id, t)
            if t - since >= 1.0:
                # Only the owner may establish departure while it is tracked.
                for guard_id in releasable:
                    self._release_guard(guard_id, t)
                self._outside_since.pop(track_id, None)
        else:
            self._outside_since.pop(track_id, None)
        return True

    def process(self, frame, t: float | None = None, *, observation_guard=None) -> list[dict]:
        # Live capture can fail or become stale while a model is running. The
        # worker's guard raises before stale observations affect an event/fee.
        # Offline and deterministic callers keep their existing behavior.
        if observation_guard is not None:
            observation_guard()
        t = time.time() if t is None else t
        if not math.isfinite(t):
            raise ValueError("Frame time must be finite")
        if self._last_process_t is not None and t <= self._last_process_t:
            raise ValueError("Frame timestamps must increase")
        self.stats.frames += 1
        W, H = self._frame_wh(frame)
        events: list[dict] = []
        yellow_line = self.role == "yellow_line"
        camera = next((cam for cam in config.get("cameras", []) if cam["id"] == self.camera_id), {})
        fps = float(camera.get("fps_process", 5))
        max_gap = max(2.0, 3.0 / fps)
        if self._last_process_t is not None and t - self._last_process_t > max_gap:
            events += self.invalidate("observation_gap", t)
        self._last_process_t = t
        if yellow_line and (self._guards_checked_t is None or t - self._guards_checked_t >= 5):
            self._refresh_guards(t=t)

        detections = self.detector.detect(frame) if frame is not None else []
        if observation_guard is not None:
            observation_guard()
        boxes = [tuple(d.xyxy) for d in detections
                 if len(d.xyxy) == 4 and all(math.isfinite(v) for v in d.xyxy)
                 and 0 <= d.xyxy[0] < d.xyxy[2] <= W
                 and 0 <= d.xyxy[1] < d.xyxy[3] <= H]
        previous_ids = set(self._last_seen)
        tracks = self.tracker.update(boxes)
        active_ids = {tid for tid, _ in tracks}
        for track_id in previous_ids - active_ids:
            events += self._interrupt_track(track_id, "track_lost", t)
        for track_id, box in tracks:
            self.stats.vehicles_seen += 1
            self._last_seen[track_id] = t
            self._boxes[track_id] = (box[0] / W, box[1] / H, box[2] / W, box[3] / H)
            nx, ny = (box[0] + box[2]) / (2 * W), box[3] / H
            zone = self.zoneset.which(self.camera_id, nx, ny, kind="forbidden") if yellow_line else None
            # Outside tracks still supply evidence for an observed departure
            # or guard recovery. Other visible vehicles do not need OCR.
            needs_plate = (not yellow_line or zone is not None or bool(self._guards)
                           or track_id in self._zone_visits or track_id in self._zone_ids)
            reading = PlateReading(None, None, 0.0)
            if not needs_plate:
                # A tracker may reuse the same ID outside the monitored area.
                self.voter.drop(track_id)
                self._identity_candidates.pop(track_id, None)
            elif frame is not None:
                crop = self._crop(frame, box)
                if crop is not None and getattr(crop, "size", 0):
                    reading = self.recognizer.read(crop)
                if observation_guard is not None:
                    observation_guard()
                # Raw provenance is authoritative even if an adapter supplies a
                # repaired canonical suggestion. Exact observations may normalize
                # case/spacing; repaired or unsupported strings remain candidates.
                raw = reading.raw_text if reading.raw_text is not None else reading.text
                parsed = parse_plate(raw, allow_ocr_correction=False)
                candidate = parsed.normalized if parsed.valid else raw
                if candidate:
                    self.stats.plates_read += 1
                old_plate, old_conf, old_votes = self.voter.result(track_id)
                contradictory = (old_plate and _is_exact_plate(old_plate) and old_conf >= .85
                                 and old_votes >= 3 and candidate and _is_exact_plate(candidate)
                                 and reading.conf >= .85 and candidate != old_plate)
                if contradictory:
                    previous_candidate, count = self._identity_candidates.get(track_id, (candidate, 0))
                    count = count + 1 if previous_candidate == candidate else 1
                    self._identity_candidates[track_id] = (candidate, count)
                    if count < 3:
                        # Do not fix an old plate while a different identity is
                        # being observed; a single OCR typo need not discard it.
                        continue
                    events += self._interrupt_track(track_id, "plate_identity_changed", t)
                    self._last_seen[track_id] = t
                    self._boxes[track_id] = (box[0] / W, box[1] / H, box[2] / W, box[3] / H)
                    trk = self.tracker.get(track_id)
                    trk.stop_anchor = None
                    trk.centroid_hist = [self.tracker._centroid(box)]
                else:
                    self._identity_candidates.pop(track_id, None)
                self.voter.observe(track_id, candidate, reading.conf, reading.char_confs)
            plate, conf, nvotes = self.voter.result(track_id)
            valid = _is_exact_plate(plate) if plate else False
            decision = route(conf, valid and nvotes >= 3,
                             auto_thr=config.get("recognition.auto_gate", 0.85),
                             low_thr=config.get("recognition.review_gate", 0.55))
            trk = self.tracker.get(track_id)
            stationary = trk.stationary(self._yellow_setting("motion_px_threshold")) if trk else False
            self._last_plate[track_id] = (plate, conf)
            if yellow_line:
                self._record_zone_observation(track_id, zone, t, frame, plate, observation_guard)
                if self._blocked_by_guard(track_id, self._boxes[track_id], zone, plate, conf, nvotes, t):
                    continue
                events += self._handle_yellow(track_id, zone, stationary, t, frame,
                                              plate, conf, decision, observation_guard=observation_guard)
            else:
                events += self._handle_parking(track_id, nx, ny, t, frame, plate, conf,
                                               observation_guard=observation_guard)
        return events

    def draw_analysis(self, frame):
        """Draw the tracks assessed on this frame and the configured contours."""
        import cv2
        import numpy as np

        image = frame.copy()
        height, width = image.shape[:2]
        for zone in self.zoneset.for_camera(self.camera_id):
            points = np.array([(round(x * (width - 1)), round(y * (height - 1)))
                               for x, y in zone.polygon], dtype=np.int32)
            cv2.polylines(image, [points], True, (0, 220, 255), 2, cv2.LINE_AA)
        for track_id, box in self._boxes.items():
            if self._last_seen.get(track_id) != self._last_process_t:
                continue
            x1, y1, x2, y2 = (round(value * extent) for value, extent in zip(
                box, (width - 1, height - 1, width - 1, height - 1)))
            cv2.rectangle(image, (x1, y1), (x2, y2), (50, 230, 65), 2, cv2.LINE_AA)
        return image

    def _crop(self, frame, box):
        try:
            x1, y1, x2, y2 = (int(v) for v in box)
            return frame[max(0, y1):y2, max(0, x1):x2]
        except Exception:
            return frame

    def _yellow_setting(self, key):
        return self._yellow_override.get(key, config.get(f"yellow_line.{key}", config.YELLOW_POLICY_DEFAULTS[key]))

    def _handle_yellow(self, track_id, zone, stationary, t, frame, plate, conf, decision,
                       *, observation_guard=None):
        if observation_guard is not None:
            observation_guard()
        ts = self._vstates.setdefault(track_id, TrackState(track_id=track_id))
        cure_seconds = self._yellow_setting("cure_sec")
        previous_zone = self._zone_ids.get(track_id)
        observed_t = t
        if zone is None and previous_zone:
            since = self._outside_since.setdefault(track_id, t)
            if t - since < 1.0:
                return []
            observed_t = since
            self._zone_ids.pop(track_id, None)
            self._outside_since.pop(track_id, None)
        elif zone is not None:
            self._outside_since.pop(track_id, None)
            if previous_zone and previous_zone != zone.id:
                return self._mark_review(track_id, "zone_changed_without_observed_departure", t)
            self._zone_ids[track_id] = zone.id
            if ts.first_in_zone_t is None:
                ts.first_in_zone_t = t
            if ts.state == VState.DETECTED and ts.detected_t is not None:
                ts.moved_during_cure |= not stationary
                if ts.moved_during_cure and t - ts.detected_t >= cure_seconds:
                    return self._mark_review(track_id, "movement_during_cure_interval", t)
        threshold = zone.threshold_n_sec if zone and zone.threshold_n_sec is not None else self._yellow_setting("threshold_n_sec")
        evs = update_track(ts, in_zone=zone is not None, stationary=stationary, t=observed_t,
                           thr_n=threshold,
                           cure=cure_seconds)
        out = []
        for e in evs:
            if e["type"] == "detected":
                shot = self._save_frame(frame, f"detect_{track_id}") if frame is not None else ""
                if observation_guard is not None:
                    observation_guard()
                vid = self._insert_detection(track_id, {
                    "plate": plate or "", "plate_valid": int(_is_exact_plate(plate or "")), "conf": conf,
                    "gate": decision.gate.value, "status": "detected",
                    "camera_id": self.camera_id, "zone": zone.name if zone else "",
                    "address": self._address(), "detected_t": t, "fixed_t": None,
                    "cleared_t": None, "first_in_zone_t": ts.first_in_zone_t,
                    "shot_detect": shot, "shot_fix": None,
                    "hour": int(t // 3600) % 24, "created_at": t}, zone, plate, t)
                self._violation_rows[track_id] = vid
                if decision.needs_training_sample:
                    active_learning.register_candidate("violations", vid, plate, conf, shot)
                out.append({"type": "detected", "id": vid, "plate": plate})
            elif e["type"] == "cured":
                vid = self._violation_rows.get(track_id)
                if vid:
                    changed = db.conn().execute(
                        "UPDATE violations SET status='cured', cleared_t=?, departed_t=? "
                        "WHERE id=? AND status='detected'", (t, observed_t, vid)).rowcount
                    db.conn().commit()
                    if changed:
                        out.append({"type": "cured", "id": vid})
            elif e["type"] == "review":
                out += self._mark_review(track_id, "departure_after_unobserved_deadline", t)
            elif e["type"] == "fixed":
                vid = self._violation_rows.get(track_id)
                shot = self._save_frame(frame, f"fix_{track_id}") if frame is not None else ""
                if vid:
                    rows = db.query("SELECT shot_detect FROM violations WHERE id=?", (vid,))
                    if not rows or not self._valid_evidence(rows[0]["shot_detect"], shot):
                        ts.fixed_t = None
                        out += self._mark_review(track_id, "evidence_missing", t)
                        continue
                    if observation_guard is not None:
                        observation_guard()
                    with db.conn() as connection:
                        changed = connection.execute(
                            "UPDATE violations SET status='fixed', fixed_t=?, shot_fix=?, plate=?, "
                            "plate_valid=?, conf=?, gate=? WHERE id=? AND status='detected'",
                            (t, shot, plate or "", int(_is_exact_plate(plate or "")), conf, decision.gate.value, vid)
                        ).rowcount
                        if changed:
                            self._notify_violation(vid, plate, t, shot)
                        # SQLite/outbox work can stall after inference. Failure
                        # here rolls the finalized row and notification back
                        # together; worker invalidation then retains review.
                        if observation_guard is not None:
                            observation_guard()
                    if changed:
                        self._update_guard(track_id, t)
                        out.append({"type": "fixed", "id": vid, "plate": plate})
        if zone is None and previous_zone:
            vid = self._violation_rows.pop(track_id, None)
            if vid:
                # Persist proof of departure before releasing the duplicate guard.
                connection = db.conn()
                with connection:
                    connection.execute("UPDATE violations SET departed_t=? WHERE id=? AND departed_t IS NULL",
                                       (observed_t, vid))
                for guard_id, guard in list(self._guards.items()):
                    if vid == guard["violation_id"]:
                        self._release_guard(guard_id, t)
            # An interrupted card remains a review task, but this observed
            # departure ends the track's occupancy and allows a later stop.
            if ts.state == VState.REVIEW:
                self._vstates[track_id] = TrackState(track_id=track_id)
            ts.first_in_zone_t = None
        return out

    def _record_zone_observation(self, track_id, zone, t, frame, plate, observation_guard):
        # The guard can suppress a new violation without suppressing observations.
        if zone is not None:
            self._observe_zone_visit(track_id, zone, t, frame, plate, observation_guard)
        elif track_id in self._zone_visits:
            since = self._outside_since.setdefault(track_id, t)
            if t - since >= 1.0:
                self._finish_zone_visit(track_id, departed_t=since, frame_t=t, frame=frame,
                                        observation_guard=observation_guard)

    def _observe_zone_visit(self, track_id, zone, t, frame, plate, observation_guard):
        current = self._zone_visits.get(track_id)
        if current and current[1] == zone.id:
            if not current[2] and _is_exact_plate(plate or ''):
                if observation_guard is not None:
                    observation_guard()
                db.update('zone_visits', current[0], {'plate': plate, 'plate_valid': 1})
                self._zone_visits[track_id] = (current[0], current[1], True)
            return
        if current:
            self._finish_zone_visit(track_id, reason='zone_changed_without_observed_departure',
                                    observation_guard=observation_guard)
        shot = self._save_visit_frame(frame, t)
        if observation_guard is not None:
            observation_guard()
        plate_valid = _is_exact_plate(plate or '')
        visit_id = db.insert('zone_visits', {'camera_id': self.camera_id, 'address': self._address(),
            'zone_id': zone.id, 'zone': zone.name, 'first_seen_t': t, 'state': 'observing',
            'plate': plate or '', 'plate_valid': int(plate_valid), 'shot_in': shot})
        self._zone_visits[track_id] = (visit_id, zone.id, plate_valid)

    def _save_visit_frame(self, frame, t):
        if frame is None:
            return None
        if self._visit_frame_t != t:
            self._visit_frame_path = self._save_frame(frame, 'visit') or None
            self._visit_frame_t = t
        return self._visit_frame_path

    def _finish_zone_visit(self, track_id, *, reason='', departed_t=None, frame_t=None,
                           frame=None, observation_guard=None):
        current = self._zone_visits.get(track_id)
        if not current:
            return
        shot = self._save_visit_frame(frame, frame_t)
        plate, _ = self._last_plate.get(track_id, (None, 0.0))
        exact = _is_exact_plate(plate or '')
        if current[2] and not exact:
            plate = None  # A late unreadable candidate must not erase a valid earlier reading.
        connection = db.conn()
        with connection:
            connection.execute("UPDATE zone_visits SET state=?, interruption_reason=?, departed_t=?, "
                               "exit_frame_t=?, shot_out=?, plate=COALESCE(?,plate), "
                               "plate_valid=CASE WHEN ? IS NULL THEN plate_valid ELSE ? END WHERE id=?",
                               ('departed' if departed_t is not None else 'interrupted', reason, departed_t,
                                frame_t if shot else None, shot or None, plate, plate,
                                int(exact), current[0]))
            if observation_guard is not None:
                observation_guard()
        self._zone_visits.pop(track_id, None)

    @staticmethod
    def _valid_evidence(*paths):
        try:
            if not paths or any(not path for path in paths):
                return False
            if len({Path(path).resolve() for path in paths}) != len(paths):
                return False
            for path in paths:
                evidence.read_jpeg(path)
            return True
        except (OSError, ValueError, SyntaxError, Warning):
            return False

    def _handle_parking(self, track_id, nx, ny, t, frame, plate, conf, *, observation_guard=None):
        if observation_guard is not None:
            observation_guard()
        zone = self.zoneset.which(self.camera_id, nx, ny, kind="paid")
        out = []
        open_rec = self._parking_open.get(track_id)
        observed_entry = track_id in self._parking_outside
        if zone is not None:
            self._outside_since.pop(track_id, None)
            self._parking_outside.pop(track_id, None)
        else:
            self._parking_outside[track_id] = t
        if zone is not None and open_rec is None:
            shot = self._save_frame(frame, f"in_{track_id}") if frame is not None else ""
            valid_image = self._valid_evidence(shot)
            if observation_guard is not None:
                observation_guard()
            status = "open" if observed_entry and valid_image else "review"
            reason = ("entry_not_observed" if not observed_entry
                      else "" if valid_image else "evidence_missing")
            pid = db.insert("parkings", {
                "plate": plate or "", "plate_valid": int(_is_exact_plate(plate or "")), "conf": conf,
                "camera_id": self.camera_id, "zone": zone.name, "enter_t": t,
                "exit_t": None, "duration_sec": None, "paid_min": None, "amount": None,
                "shot_in": shot, "shot_out": None, "sent": 0,
                "status": status, "review_reason": reason,
                "hour": int(t // 3600) % 24, "created_at": t})
            self._parking_open[track_id] = {"id": pid, "enter_t": t, "shot_in": shot,
                                            "zone": zone.name, "zone_id": zone.id}
            out.append({"type": "enter" if status == "open" else "review", "id": pid,
                        "track_id": track_id, "t": t})
        elif zone is not None and open_rec is not None and zone.id != open_rec["zone_id"]:
            changed = db.conn().execute(
                "UPDATE parkings SET status='review', review_reason=? WHERE id=? AND status='open'",
                ("zone_changed_without_observed_departure", open_rec["id"])).rowcount
            db.conn().commit()
            if changed:
                out.append({"type": "review", "table": "parkings", "id": open_rec["id"],
                            "reason": "zone_changed_without_observed_departure"})
        elif zone is None and open_rec is not None:
            since = self._outside_since.setdefault(track_id, t)
            if t - since < 1.0:
                return []
            pid = open_rec["id"]
            shot_out = self._save_frame(frame, f"out_{track_id}") if frame is not None else ""
            valid_image = self._valid_evidence(open_rec["shot_in"], shot_out)
            if observation_guard is not None:
                observation_guard()
            if not valid_image:
                changed = db.conn().execute(
                    "UPDATE parkings SET status='review', review_reason='evidence_missing' "
                    "WHERE id=? AND status='open'", (pid,)).rowcount
                db.conn().commit()
                if changed:
                    out.append({"type": "review", "table": "parkings", "id": pid,
                                "reason": "evidence_missing"})
            elif (not _is_exact_plate(plate) or
                  conf < config.get("recognition.auto_gate", .85) or
                  self.voter.result(track_id)[2] < 3):
                # A visible trajectory does not establish an account identity.
                # Keep the raw candidate/evidence, with no bill or notification.
                changed = db.conn().execute(
                    "UPDATE parkings SET status='review', review_reason='plate_unverified', "
                    "plate=?, plate_valid=0, conf=?, shot_out=? WHERE id=? AND status='open'",
                    (plate or "", conf, shot_out, pid)).rowcount
                db.conn().commit()
                if changed:
                    out.append({"type": "review", "table": "parkings", "id": pid,
                                "reason": "plate_unverified"})
            else:
                factor = config.get("parking.accelerated_time_factor", 1)
                total = (t - open_rec["enter_t"]) * factor
                fee = calc_fee(total, free_min=config.get("parking.free_minutes", 15),
                               tariff=config.get("parking.tariff_per_hour", 100))
                with db.conn() as connection:
                    changed = connection.execute(
                        "UPDATE parkings SET status='completed', exit_t=?, duration_sec=?, paid_min=?, "
                        "amount=?, shot_out=?, plate=?, plate_valid=?, conf=? WHERE id=? AND status='open'",
                        (t, total, fee.paid_minutes, fee.amount, shot_out, plate or "",
                         int(_is_exact_plate(plate or "")), conf, pid)).rowcount
                    if changed:
                        self._notify_parking(pid, plate, fee.amount, total)
                    if observation_guard is not None:
                        observation_guard()
                if changed:
                    out.append({"type": "exit", "id": pid, "amount": fee.amount})
            self._parking_open.pop(track_id, None)
            self._outside_since.pop(track_id, None)
        return out

    def _notify_violation(self, vid, plate, t, shot):
        # Called inside the same transaction as event finalization.
        outbox.enqueue("violations", vid, commit=False)

    def _notify_parking(self, pid, plate, amount, total):
        outbox.enqueue("parkings", pid, commit=False)

    def _address(self) -> str:
        for cam in config.get("cameras", []):
            if cam.get("id") == self.camera_id:
                return cam.get("address", "")
        return ""
