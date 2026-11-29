import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from backend.app.logic.parking import calc_fee
from backend.app.logic.yellow_line import TrackState, update_track, VState
from backend.app.pipeline.kz_plate import parse_plate, is_valid_kz

def test_fee_table_from_tz():
    cases = [
        (15 * 60, 0),
        (16 * 60, 100),
        (75 * 60, 100),
        (76 * 60, 200),
        (135 * 60, 200),
        (185 * 60, 300),
    ]
    for total_sec, expected in cases:
        res = calc_fee(total_sec, free_min=15, tariff=100)
        assert res.amount == expected, f"{total_sec/60} мин -> {res.amount}, ждали {expected}"

def test_fee_boundaries():
    assert calc_fee(0).amount == 0
    assert calc_fee(15 * 60).amount == 0
    assert calc_fee(15 * 60 + 1).amount == 100
    assert calc_fee(24 * 3600).amount == (24 * 60 - 15 + 59) // 60 * 100

def test_fee_configurable_tariff():
    assert calc_fee(75 * 60, free_min=30, tariff=200).amount == 200

def test_violation_fixed():
    ts = TrackState(track_id=1)
    N, CURE = 120, 60
    assert update_track(ts, True, True, t=0, thr_n=N, cure=CURE) == []
    assert ts.state == VState.DWELLING
    ev = update_track(ts, True, True, t=120, thr_n=N, cure=CURE)
    assert ev and ev[0]["type"] == "detected"
    assert ts.state == VState.DETECTED
    ev = update_track(ts, True, True, t=181, thr_n=N, cure=CURE)
    assert ev and ev[0]["type"] == "fixed"
    assert ts.state == VState.FIXED

def test_violation_cured():
    ts = TrackState(track_id=2)
    N, CURE = 120, 60
    update_track(ts, True, True, t=0, thr_n=N, cure=CURE)
    update_track(ts, True, True, t=125, thr_n=N, cure=CURE)
    assert ts.state == VState.DETECTED
    ev = update_track(ts, False, True, t=150, thr_n=N, cure=CURE)
    assert ev and ev[0]["type"] == "cured"
    assert ts.state == VState.CURED

def test_passing_car_not_violation():
    ts = TrackState(track_id=3)
    N, CURE = 120, 60
    for t in range(0, 300, 5):
        ev = update_track(ts, True, False, t=t, thr_n=N, cure=CURE)
        assert all(e["type"] != "fixed" for e in ev)
    assert ts.state == VState.MOVING

def test_kz_plate_private():
    r = parse_plate("689 BAK 20")
    assert r.valid and r.plate_type == "private"
    assert r.region_code == "20" and r.region_name == "Ұлытау обл." and r.is_local

def test_kz_plate_ocr_correction():
    r = parse_plate("6O9BAK2O")
    assert r.normalized == "609 BAK 20"
    assert r.corrections >= 1

def test_kz_plate_company_and_invalid():
    assert parse_plate("123 AB 01").plate_type == "company"
    assert not is_valid_kz("HELLO")
    assert parse_plate("689 BAK 99").valid is False

if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-v"]))
