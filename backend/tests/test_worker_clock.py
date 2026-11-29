"""Worker timing and startup checks without CV models, network or sleeping."""
import sys
from types import SimpleNamespace

import pytest

from backend import worker
from backend.app import config
from backend.worker import FrameClock

EPOCH = 1_800_000_000.0


def test_file_timestamps_follow_media_time_not_processing_speed():
    fast = FrameClock(live=False, epoch_anchor=EPOCH, fps=25)
    slow = FrameClock(live=False, epoch_anchor=EPOCH, fps=25)
    for index, msec in [(0, 0), (25, 1000), (3000, 120000), (4500, 180000)]:
        a = fast.timestamp(frame_index=index, position_msec=msec, monotonic_now=index / 1000)
        b = slow.timestamp(frame_index=index, position_msec=msec, monotonic_now=index * 10)
        assert a == b == EPOCH + msec / 1000


def test_invalid_or_stalled_media_position_uses_frame_fps_fallback():
    clock = FrameClock(live=False, epoch_anchor=EPOCH, fps=25)
    positions = [(0, 0), (25, 0), (50, float("nan")), (75, -1), (100, 2000)]
    values = [clock.timestamp(frame_index=i, position_msec=p) for i, p in positions]
    assert values == [EPOCH + seconds for seconds in range(5)]


def test_valid_media_position_does_not_require_fps():
    clock = FrameClock(live=False, epoch_anchor=EPOCH, fps=float("nan"))
    assert clock.timestamp(frame_index=0, position_msec=0) == EPOCH
    assert clock.timestamp(frame_index=10, position_msec=120000) == EPOCH + 120


def test_unusable_media_position_and_fps_fail_instead_of_inventing_duration():
    clock = FrameClock(live=False, epoch_anchor=EPOCH, fps=0)
    with pytest.raises(ValueError, match="no valid FPS"):
        clock.timestamp(frame_index=10, position_msec=float("nan"))


def test_fallback_cannot_move_time_backwards():
    clock = FrameClock(live=False, epoch_anchor=EPOCH, fps=25)
    clock.timestamp(frame_index=25, position_msec=10000)
    with pytest.raises(ValueError, match="advances reliably"):
        clock.timestamp(frame_index=50, position_msec=0)


def test_live_timestamps_use_monotonic_elapsed_and_unix_anchor():
    clock = FrameClock(live=True, epoch_anchor=EPOCH, monotonic_anchor=500)
    assert clock.timestamp(monotonic_now=500) == EPOCH
    assert clock.timestamp(monotonic_now=620) == EPOCH + 120
    with pytest.raises(ValueError, match="backwards"):
        clock.timestamp(monotonic_now=619)


@pytest.mark.parametrize("live,simulate", [(True, False), (True, True), (False, False)])
def test_acceleration_requires_explicit_file_simulation(live, simulate):
    with pytest.raises(ValueError, match="requires --simulate-time"):
        FrameClock(live=live, epoch_anchor=EPOCH, accel=60, simulate_time=simulate)


@pytest.mark.parametrize("accel", [0, -1, float("nan"), float("inf")])
def test_invalid_acceleration_is_rejected(accel):
    with pytest.raises(ValueError, match="finite positive"):
        FrameClock(live=False, epoch_anchor=EPOCH, accel=accel, simulate_time=True)


def test_file_simulation_scales_media_elapsed_once():
    clock = FrameClock(live=False, epoch_anchor=EPOCH, fps=25, accel=60, simulate_time=True)
    assert clock.timestamp(frame_index=25, position_msec=1000) == EPOCH + 60


def test_live_source_cannot_be_labelled_as_file_simulation():
    with pytest.raises(ValueError, match="only supported"):
        FrameClock(live=True, epoch_anchor=EPOCH, simulate_time=True)


def test_worker_fails_before_opening_source_when_detector_is_unavailable(monkeypatch, caplog):
    engine = SimpleNamespace(detector=SimpleNamespace(available=False), invalidate=lambda *args, **kwargs: [])
    monkeypatch.setattr(worker, "VisionEngine", lambda *args: engine)
    monkeypatch.setattr(worker, "build_zoneset", lambda: None)
    monkeypatch.setitem(sys.modules, "cv2", SimpleNamespace())
    with pytest.raises(SystemExit) as exc:
        worker.run("CAM-01", "unused.mp4", "yellow_line")
    assert exc.value.code == 3
    assert "Детектор ТС недоступен" in caplog.text


def test_worker_allows_unknown_plates_and_uses_file_timestamps(monkeypatch, caplog):
    processed = []
    stats = SimpleNamespace(frames=0, vehicles_seen=0, plates_read=0)

    def process(frame, t):
        processed.append(t)
        stats.frames += 1
        return []

    engine = SimpleNamespace(detector=SimpleNamespace(available=True),
                             recognizer=SimpleNamespace(available=False),
                             stats=stats, process=process, invalidate=lambda *args, **kwargs: [])

    class Capture:
        index = -1
        released = False

        def isOpened(self):
            return True

        def get(self, prop):
            return 5 if prop == 1 else self.index * 200

        def read(self):
            self.index += 1
            return (True, object()) if self.index < 6 else (False, None)

        def release(self):
            self.released = True

    capture = Capture()
    monkeypatch.setitem(sys.modules, "cv2", SimpleNamespace(
        VideoCapture=lambda source: capture, CAP_PROP_FPS=1, CAP_PROP_POS_MSEC=2))
    monkeypatch.setattr(worker, "VisionEngine", lambda *args: engine)
    monkeypatch.setattr(worker, "build_zoneset", lambda: None)
    monkeypatch.setattr(worker.time, "time", lambda: EPOCH)
    monkeypatch.setattr(worker.time, "monotonic", lambda: 500)
    worker.run("CAM-01", "unused.mp4", "yellow_line")
    assert processed == [EPOCH + i / 5 for i in range(6)]
    assert capture.released
    assert "OCR недоступен" in caplog.text
