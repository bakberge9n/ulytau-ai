from __future__ import annotations
from dataclasses import dataclass, field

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

    def displacement(self) -> float:
        if len(self.centroid_hist) < 2:
            return 0.0
        (x0, y0), (x1, y1) = self.centroid_hist[-2], self.centroid_hist[-1]
        return ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5

class IoUTracker:
    def __init__(self, iou_thr: float = 0.3, max_missed: int = 15):
        self.iou_thr = iou_thr
        self.max_missed = max_missed
        self._tracks: list[Track] = []
        self._next = 1

    @staticmethod
    def _centroid(box):
        return ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)

    def update(self, boxes: list[tuple]) -> list[tuple[int, tuple]]:
        assigned = []
        used = set()
        for t in self._tracks:
            best, best_iou = -1, self.iou_thr
            for i, b in enumerate(boxes):
                if i in used:
                    continue
                v = iou(t.box, b)
                if v >= best_iou:
                    best, best_iou = i, v
            if best >= 0:
                used.add(best)
                t.last_box, t.box = t.box, boxes[best]
                t.centroid_hist.append(self._centroid(boxes[best]))
                t.centroid_hist = t.centroid_hist[-30:]
                t.missed = 0
                assigned.append((t.id, boxes[best]))
            else:
                t.missed += 1
        for i, b in enumerate(boxes):
            if i not in used:
                t = Track(self._next, b, b, 0, [self._centroid(b)])
                self._tracks.append(t)
                assigned.append((t.id, b))
                self._next += 1
        self._tracks = [t for t in self._tracks if t.missed <= self.max_missed]
        return assigned

    def get(self, track_id: int) -> Track | None:
        return next((t for t in self._tracks if t.id == track_id), None)
