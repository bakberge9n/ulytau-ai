"""Controlled acquisition/consumer races; no network, models, or timed sleeps."""
import queue
import threading

import pytest

from backend.app.live_capture import LatestFrameCapture, LiveCaptureError


class ManualClock:
    value = 100.0

    def __call__(self):
        return self.value


class ControlledCapture:
    def __init__(self, clock):
        self.clock = clock
        self.incoming = queue.Queue()
        self.read_requests = 0
        self.condition = threading.Condition()
        self.released = threading.Event()
        self.read_thread = None
        self.release_thread = None

    def read(self):
        self.read_thread = threading.get_ident()
        with self.condition:
            self.read_requests += 1
            self.condition.notify_all()
        item = self.incoming.get(timeout=2)
        if item is None:
            return False, None
        frame, timestamp = item
        self.clock.value = timestamp
        return True, frame

    def release(self):
        self.release_thread = threading.get_ident()
        self.released.set()

    def wait_reads(self, count):
        with self.condition:
            assert self.condition.wait_for(lambda: self.read_requests >= count, timeout=1)

    def feed(self, frame, timestamp):
        count = self.read_requests
        self.incoming.put((frame, timestamp))
        # Entering the next read proves the previous packet was published.
        self.wait_reads(count + 1)


@pytest.fixture
def acquisition():
    clock = ManualClock()
    cap = ControlledCapture(clock)
    source = LatestFrameCapture(cap, clock=clock).start()
    cap.wait_reads(1)
    yield source, cap, clock
    cap.incoming.put(None)
    assert source.close(timeout=1)
    assert cap.released.is_set()
    assert cap.read_thread == cap.release_thread != threading.get_ident()


def test_slow_consumer_gets_latest_frame_without_replaying_backlog(acquisition):
    source, cap, clock = acquisition
    for index in range(1, 101):
        cap.feed(index, 100 + index / 100)
    packet = source.next_frame(max_age=2)
    assert packet.frame == packet.sequence == 100
    assert packet.received_monotonic == 101
    metrics = source.metrics()
    assert metrics == {'capture_state': 'running', 'dropped_frames': 99,
                       'received_frames': 100, 'input_fps': pytest.approx(100)}
    cap.feed(101, 101.01)
    following = source.next_frame(after_sequence=packet.sequence)
    assert following.frame == 101
    assert source.metrics()['dropped_frames'] == 99


def test_disconnect_discards_unprocessed_slot_and_never_replays_it(acquisition):
    source, cap, clock = acquisition
    cap.feed('old frame', 101)
    cap.incoming.put(None)
    assert cap.released.wait(timeout=1)
    with pytest.raises(LiveCaptureError, match='stream_interrupted'):
        source.next_frame()
    assert source.metrics()['capture_state'] == 'interrupted'


def test_frame_that_ages_during_inference_is_rejected(acquisition):
    source, cap, clock = acquisition
    cap.feed('frame', 101)
    packet = source.next_frame(max_age=2)
    source.assert_fresh(packet, max_age=2)
    clock.value = 103.001
    with pytest.raises(LiveCaptureError, match='stale_frame'):
        source.assert_fresh(packet, max_age=2)


def test_stale_slot_is_not_sent_to_inference(acquisition):
    source, cap, clock = acquisition
    cap.feed('stale frame', 101)
    clock.value = 104
    with pytest.raises(LiveCaptureError, match='stale_frame'):
        source.next_frame(max_age=2)


def test_rate_limit_selects_newest_frame_at_sampling_boundary(acquisition):
    source, cap, clock = acquisition
    cap.feed('first', 101)
    first = source.next_frame()
    result = []
    consumer = threading.Thread(target=lambda: result.append(source.next_frame(
        after_sequence=first.sequence, not_before=101.5, max_age=2)))
    consumer.start()
    cap.feed('discarded', 101.1)
    cap.feed('newest', 101.5)
    consumer.join(timeout=1)
    assert not consumer.is_alive()
    assert result[0].frame == 'newest'
    assert result[0].received_monotonic == 101.5


def test_shutdown_does_not_release_while_reader_is_blocked(acquisition):
    source, cap, clock = acquisition
    assert not source.close(timeout=0.01)
    assert not cap.released.is_set()
    cap.incoming.put(None)
    assert source.close(timeout=1)
    assert cap.released.is_set()


def test_backwards_capture_clock_is_a_failure(acquisition):
    source, cap, clock = acquisition
    cap.feed('first', 101)
    cap.incoming.put(('invalid', 100.5))
    assert cap.released.wait(timeout=1)
    with pytest.raises(LiveCaptureError, match='invalid_clock'):
        source.next_frame()


def test_equal_clock_ticks_keep_latest_unconsumed_frame_without_fake_time(acquisition):
    source, cap, clock = acquisition
    cap.feed('older within this tick', 101)
    cap.feed('newest within this tick', 101)
    packet = source.next_frame()
    assert packet.frame == 'newest within this tick'
    assert packet.received_monotonic == 101
    assert packet.sequence == 2
    assert source.metrics() == {'capture_state': 'running', 'dropped_frames': 1,
                                'received_frames': 2, 'input_fps': None}


def test_consumed_tick_is_not_replayed_even_after_sampling_deadline(acquisition, monkeypatch):
    source, cap, clock = acquisition
    cap.feed('consumed', 101)
    first = source.next_frame()
    cap.feed('same tick after consumer', 101)
    # A sample deadline passing cannot make a second frame from the same clock
    # tick into a new elapsed-time observation. Wait for a genuinely newer tick.
    clock.value = 101.25
    waiting = threading.Event()
    original_wait = source._condition.wait

    def observe_wait(*args, **kwargs):
        waiting.set()
        return original_wait(*args, **kwargs)

    monkeypatch.setattr(source._condition, 'wait', observe_wait)
    results, errors = [], []

    def consume():
        try:
            results.append(source.next_frame(after_sequence=first.sequence,
                not_before=101.2, timeout=2))
        except Exception as error:
            errors.append(error)

    consumer = threading.Thread(target=consume)
    consumer.start()
    assert waiting.wait(timeout=1)
    assert not results and not errors
    cap.feed('new clock tick', 101.5)
    consumer.join(timeout=1)
    assert not consumer.is_alive() and not errors
    assert len(results) == 1
    assert results[0].frame == 'new clock tick'
    assert results[0].received_monotonic == 101.5
    assert results[0].received_monotonic > first.received_monotonic


def test_no_first_frame_has_a_bounded_consumer_deadline():
    clock = ManualClock()
    cap = ControlledCapture(clock)
    # Real monotonic clock only controls this short wait; no camera or sleep.
    source = LatestFrameCapture(cap).start()
    cap.wait_reads(1)
    try:
        with pytest.raises(LiveCaptureError, match='stale_frame'):
            source.next_frame(timeout=0.01)
    finally:
        cap.incoming.put(None)
        assert source.close(timeout=1)


def test_runtime_frame_age_is_explicit_and_continues_aging(app_state):
    from backend.app import runtime
    runtime.write_status('CAM-01', 'running', now=100, source_kind='live',
                         last_frame_received_at=99.5, frame_age_seconds=0.5,
                         dropped_frames=12, capture_state='running', max_frame_age_seconds=2)
    item = runtime.read_statuses(now=102)['CAM-01']
    assert item['frame_age_seconds'] == 2.5
    assert item['last_frame_received_at'] == 99.5
    assert item['dropped_frames'] == 12
    assert item['max_frame_age_seconds'] == 2
    assert item['source_kind'] == 'live'


def test_runtime_rejects_invalid_or_untrusted_capture_fields(app_state):
    from backend.app import runtime
    with pytest.raises(ValueError):
        runtime.write_status('CAM-01', 'running', frame_age_seconds=float('nan'))
    with pytest.raises(ValueError):
        runtime.write_status('CAM-01', 'running', dropped_frames='private-url')
    with pytest.raises(ValueError):
        runtime.write_status('CAM-01', 'running', capture_state='rtsp://private-source')
