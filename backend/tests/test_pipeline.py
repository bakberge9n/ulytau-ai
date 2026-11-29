import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from backend.app.pipeline.temporal import TemporalVoter
from backend.app.pipeline.confidence import route, Gate
from backend.app.pipeline.zones import Zone, ZoneSet, point_in_poly

def test_temporal_voting_picks_majority():
    v = TemporalVoter()
    v.observe(1, "689 BAK 20", 0.80)
    v.observe(1, "689 BAK 20", 0.88)
    v.observe(1, "689 8AK 20", 0.40)
    v.observe(1, "689 BAK 20", 0.75)
    text, conf, n = v.result(1)
    assert text == "689 BAK 20"
    assert n == 3 and conf > 0.6

def test_confidence_routing():
    assert route(0.95, True).gate == Gate.AUTO
    assert route(0.70, True).gate == Gate.REVIEW
    assert route(0.30, False).gate == Gate.REJECT
    assert route(0.70, True).needs_training_sample is True

def test_zone_point_in_poly():
    square = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)]
    assert point_in_poly(0.5, 0.5, square)
    assert not point_in_poly(1.5, 0.5, square)

def test_zoneset_which():
    z = Zone(id="z1", name="Зона 1", kind="forbidden",
             polygon=[[0.2, 0.2], [0.8, 0.2], [0.8, 0.5], [0.2, 0.5]], camera_id="CAM-01")
    zs = ZoneSet(zones=[z])
    assert zs.which("CAM-01", 0.5, 0.35).id == "z1"
    assert zs.which("CAM-01", 0.5, 0.9) is None
    assert zs.which("CAM-02", 0.5, 0.35) is None

if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-v"]))
