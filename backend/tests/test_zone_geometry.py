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


def test_saved_line_band_changes_worker_zone_and_keeps_previous_geometry():
    from fastapi.testclient import TestClient
    from backend.app import runtime
    from backend.app.main import app
    from backend.tests.test_api import login
    from backend.worker import build_zoneset

    with TestClient(app) as client:
        admin, operator = login(client, "admin"), login(client)
        camera = "CAM-01"
        path = f"/api/admin/cameras/{camera}/zone-history"
        initial = client.get("/api/settings", headers=admin)
        other_zones = [zone for zone in initial.json()["zones"] if zone["camera_id"] != camera]
        other_revision = runtime.camera_config_revision("CAM-02")
        line = {"id": "line-example", "name": "Test band", "kind": "forbidden", "camera_id": camera}
        before = None
        for y, included, excluded in ((.2, .25, .65), (.6, .65, .25)):
            line["polygon"] = [[.15,y],[.8,y],[.8,y+.1],[.15,y+.1]]
            current = client.get("/api/settings", headers=admin)
            saved = client.put("/api/settings", headers={**admin, "If-Match": current.headers["ETag"]},
                               json={"zones": [*other_zones, line]})
            assert saved.json()["affected_cameras"] == [camera]
            zones = build_zoneset()
            assert zones.which(camera, .5, included, "forbidden").id == line["id"]
            assert zones.which(camera, .5, excluded, "forbidden") is None
            if before is None:
                before = line["polygon"]
        assert runtime.camera_config_revision("CAM-02") == other_revision
        assert client.get(path, headers=operator).status_code == 403
        assert client.get(path, headers=admin).json()["items"][0]["zones"][0]["polygon"] == before


def test_assistant_opens_zone_editor_for_configurable_stop_delay():
    from backend.app.assistant import local_plan

    plan = local_plan("Где поменять порог жёлтой линии на 17 секунд у камеры CAM-01?")
    assert plan is not None and (plan.action, plan.section) == ("navigate", "zones")
    assert (plan.camera_query or (plan.camera_queries or [None])[0]).casefold() == "cam-01"
