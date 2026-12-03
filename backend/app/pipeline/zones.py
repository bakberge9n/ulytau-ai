from __future__ import annotations
from dataclasses import dataclass, field

def point_in_poly(x: float, y: float, poly: list[tuple[float, float]]) -> bool:
    inside = False
    n = len(poly)
    j = n - 1
    for i in range(n):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / (yj - yi + 1e-12) + xi):
            inside = not inside
        j = i
    return inside

@dataclass
class Zone:
    id: str
    name: str
    kind: str
    polygon: list
    camera_id: str
    threshold_n_sec: int | None = None

    def contains_norm(self, nx: float, ny: float) -> bool:
        return point_in_poly(nx, ny, [(p[0], p[1]) for p in self.polygon])

@dataclass
class ZoneSet:
    zones: list = field(default_factory=list)

    def for_camera(self, camera_id: str, kind: str | None = None):
        return [z for z in self.zones
                if z.camera_id == camera_id and (kind is None or z.kind == kind)]

    def which(self, camera_id: str, nx: float, ny: float, kind: str | None = None):
        for z in self.for_camera(camera_id, kind):
            if z.contains_norm(nx, ny):
                return z
        return None
