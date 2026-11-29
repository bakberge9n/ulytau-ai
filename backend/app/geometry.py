"""Validation of simple normalized polygons, independent of the vision runtime."""
from __future__ import annotations

import math

EPSILON = 1e-12


def _cross(a, b, c):
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _on_segment(a, b, point):
    return (abs(_cross(a, b, point)) <= EPSILON
            and min(a[0], b[0]) - EPSILON <= point[0] <= max(a[0], b[0]) + EPSILON
            and min(a[1], b[1]) - EPSILON <= point[1] <= max(a[1], b[1]) + EPSILON)


def _intersects(a, b, c, d):
    ab_c, ab_d = _cross(a, b, c), _cross(a, b, d)
    cd_a, cd_b = _cross(c, d, a), _cross(c, d, b)
    opposite_ab = ((ab_c > EPSILON and ab_d < -EPSILON)
                   or (ab_c < -EPSILON and ab_d > EPSILON))
    opposite_cd = ((cd_a > EPSILON and cd_b < -EPSILON)
                   or (cd_a < -EPSILON and cd_b > EPSILON))
    if opposite_ab and opposite_cd:
        return True
    return (_on_segment(a, b, c) or _on_segment(a, b, d)
            or _on_segment(c, d, a) or _on_segment(c, d, b))


def validate_polygon(points) -> list[tuple[float, float]]:
    """Return a simple contour or raise ValueError with a safe operator message.

    Accept clockwise/anticlockwise, concave contours and continuing collinear
    edges. A single repeated closing point is normalized away. Touches, crossed
    nonadjacent edges, backward overlapping edges and repeated vertices fail.
    With at most 100 vertices the quadratic edge check stays bounded.
    """
    if not isinstance(points, (list, tuple)) or not 3 <= len(points) <= 100:
        raise ValueError("Зона должна содержать от 3 до 100 вершин")
    normalized = []
    for point in points:
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            raise ValueError("Каждая вершина должна содержать координаты X и Y")
        if any(type(value) not in (int, float) or not math.isfinite(value)
               or not 0 <= value <= 1 for value in point):
            raise ValueError("Координаты зоны должны быть конечными числами от 0 до 1")
        normalized.append((float(point[0]), float(point[1])))
    if normalized[0] == normalized[-1]:
        normalized.pop()
    if len(normalized) < 3 or len(set(normalized)) != len(normalized):
        raise ValueError("Вершины зоны не должны повторяться")
    size = len(normalized)
    area = sum(a[0] * b[1] - b[0] * a[1]
               for a, b in zip(normalized, normalized[1:] + normalized[:1]))
    if abs(area) <= EPSILON:
        raise ValueError("Зона должна иметь ненулевую площадь")
    for index, vertex in enumerate(normalized):
        previous, following = normalized[index - 1], normalized[(index + 1) % size]
        dot = ((previous[0] - vertex[0]) * (following[0] - vertex[0])
               + (previous[1] - vertex[1]) * (following[1] - vertex[1]))
        if abs(_cross(previous, vertex, following)) <= EPSILON and dot > EPSILON:
            raise ValueError("Рёбра зоны не должны накладываться друг на друга")
    for first in range(size):
        a, b = normalized[first], normalized[(first + 1) % size]
        for second in range(first + 1, size):
            if second == first + 1 or (first == 0 and second == size - 1):
                continue  # Adjacent edges may share exactly their common vertex.
            c, d = normalized[second], normalized[(second + 1) % size]
            if _intersects(a, b, c, d):
                raise ValueError("Контур зоны не должен пересекать или касаться сам себя")
    return normalized
