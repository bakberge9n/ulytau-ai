"""Zone contours must describe a simple non-degenerate normalized polygon."""
import pytest

from backend.app.main import ZoneSettings


INVALID_CONTOURS = [
    [(0, 0), (1, 1), (0, 1), (.8, 0)],  # Crossed, nonzero signed area.
    [(0, 0), (1, 0), (1, 1), (0, 1), (1, 0)],  # Repeated non-closing vertex.
    [(0, 0), (.8, 0), (.2, 0), (1, 1), (0, 1)],  # Adjacent overlapping edges.
    [(0, 0), (1, 0), (1, 1), (0, 1), (.25, 0), (.75, 0)],  # Nonadjacent overlap.
]


@pytest.mark.parametrize("points", INVALID_CONTOURS)
def test_api_rejects_invalid_contours(points):
    with pytest.raises(ValueError):
        ZoneSettings(id="z", name="Zone", kind="forbidden", camera_id="CAM", polygon=points)


@pytest.mark.parametrize("points", INVALID_CONTOURS + [
    [(0, 0), (.5, .5), (1, 1)],
    [(0, 0), (float("nan"), .5), (1, 1)],
    [(0, 0), (float("inf"), .5), (1, 1)],
    [(0, 0), (1.1, .5), (1, 1)],
    [(0, 0), (1, 1)],
    [(0, 0), (1, 0), (1, 0), (0, 1)],
])
def test_geometry_rejects_intersections_and_degenerate_points(points):
    from backend.app.geometry import validate_polygon
    with pytest.raises(ValueError):
        validate_polygon(points)


@pytest.mark.parametrize("points", [
    [(0, 0), (1, 0), (1, 1), (0, 1)],
    [(0, 0), (0, 1), (1, 1), (1, 0)],
    [(0, 0), (1, 0), (1, 1), (.5, .5), (0, 1)],  # Simple concave polygon.
    [(0, 0), (.5, 0), (1, 0), (1, 1), (0, 1)],  # Collinear continuing edge.
])
def test_valid_convex_and_concave_polygons_are_preserved(points):
    from backend.app.geometry import validate_polygon
    assert validate_polygon(points) == points


def test_explicit_closing_vertex_is_normalized_once():
    from backend.app.geometry import validate_polygon
    points = [(0, 0), (1, 0), (1, 1), (0, 1)]
    assert validate_polygon(points + [points[0]]) == points
