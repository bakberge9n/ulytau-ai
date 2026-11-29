from __future__ import annotations
from dataclasses import dataclass, field
import math
from statistics import median


def iou(a, b) -> float:
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0, ix2 - ix1), max(0, iy2 - iy1)
    inter = iw * ih
    ua = (ax2 - ax1) * (ay2 - ay1) + (bx2 - bx1) * (by2 - by1) - inter
    return inter / ua if ua > 0 else 0.0


@dataclass
class Track:
    id: int
    box: tuple
    last_box: tuple
    missed: int = 0
    centroid_hist: list = field(default_factory=list)
    stop_anchor: tuple | None = None

    def displacement(self) -> float:
        if len(self.centroid_hist) < 2:
            return 0.0
        (x0, y0), (x1, y1) = self.centroid_hist[-2:]
        return math.hypot(x1 - x0, y1 - y0)

    def stationary(self, threshold: float) -> bool:
        """Compare a median-filtered position to the start of this stop.

        Adjacent-frame movement cannot identify a slow drive-through: even a
        long journey could have every individual step below the threshold.
        Three observations reject an isolated bbox twitch. This is a pixel
        tolerance, not a calibrated physical-speed measurement.
        """
        points = self.centroid_hist[-3:]
        position = (median(p[0] for p in points), median(p[1] for p in points))
        if self.stop_anchor is None:
            self.stop_anchor = position
        if math.dist(position, self.stop_anchor) >= threshold:
            self.stop_anchor = position
            return False
        return True


class IoUTracker:
    def __init__(self, iou_thr: float = 0.3, max_missed: int = 0):
        self.iou_thr = iou_thr
        self.max_missed = max_missed
        self._tracks: list[Track] = []
        self._next = 1

    @staticmethod
    def _centroid(box):
        return ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)

    def update(self, boxes: list[tuple]) -> list[tuple[int, tuple]]:
        # Assign best overlap globally rather than letting list order consume
        # another track's much better candidate. IoU still cannot prove identity
        # through occlusion; default missed=0 intentionally starts a new ID.
        candidates = sorted(
            ((iou(track.box, box), ti, bi)
             for ti, track in enumerate(self._tracks)
             for bi, box in enumerate(boxes)
             if iou(track.box, box) >= self.iou_thr), reverse=True)
        matches, used = {}, set()
        for _, ti, bi in candidates:
            if ti not in matches and bi not in used:
                matches[ti] = bi
                used.add(bi)
        assigned = []
        for ti, track in enumerate(self._tracks):
            if ti in matches:
                box = boxes[matches[ti]]
                track.last_box, track.box = track.box, box
                track.centroid_hist.append(self._centroid(box))
                track.centroid_hist = track.centroid_hist[-30:]
                track.missed = 0
                assigned.append((track.id, box))
            else:
                track.missed += 1
        for bi, box in enumerate(boxes):
            if bi not in used:
                track = Track(self._next, box, box, 0, [self._centroid(box)])
                self._tracks.append(track)
                assigned.append((track.id, box))
                self._next += 1
        self._tracks = [track for track in self._tracks if track.missed <= self.max_missed]
        return assigned

    def get(self, track_id: int) -> Track | None:
        return next((track for track in self._tracks if track.id == track_id), None)

    def reset(self) -> None:
        self._tracks.clear()
