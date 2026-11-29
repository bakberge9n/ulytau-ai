"""A source failure before COMMIT must roll back both the event and its outbox."""
import numpy as np
import pytest

from backend.app import config, db
from backend.app.live_capture import LiveCaptureError
from backend.tests.test_live_observation_guard import make_engine


@pytest.mark.parametrize('role', ['yellow_line', 'parking'])
def test_disconnect_after_outbox_enqueue_rolls_back_finalization(role, monkeypatch):
    cfg = config.load()
    cfg['yellow_line'].update(threshold_n_sec=2, cure_sec=2)
    # Only create a durable local queue entry. No dispatcher or provider runs.
    cfg['notifications']['telegram_enabled'] = True
    config.save(cfg)
    engine = make_engine(role)
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    if role == 'yellow_line':
        for timestamp in range(4):
            engine.process(frame, t=timestamp)
        table, method, final_t, initial = 'violations', '_notify_violation', 4, 'detected'
    else:
        engine.detector.box = (30, 50, 70, 90)
        engine.process(frame, t=0)  # A real outside-to-inside trajectory is required.
        engine.detector.box = (30, 30, 70, 70)
        for timestamp in range(1, 5):
            engine.process(frame, t=timestamp)
        engine.detector.box = (30, 50, 70, 90)
        engine.process(frame, t=5)
        table, method, final_t, initial = 'parkings', '_notify_parking', 6, 'open'
    assert db.query(f'SELECT status FROM {table}') == [{'status': initial}]
    disconnected = False

    def guard():
        if disconnected:
            raise LiveCaptureError('stream_interrupted')

    original = getattr(engine, method)

    def enqueue_then_disconnect(*args, **kwargs):
        nonlocal disconnected
        original(*args, **kwargs)
        # This read is inside the same transaction, before its commit. It proves
        # the regression exercises rollback rather than disabling the queue.
        assert db.query('SELECT COUNT(*) n FROM notification_jobs') == [{'n': 1}]
        disconnected = True

    monkeypatch.setattr(engine, method, enqueue_then_disconnect)
    with pytest.raises(LiveCaptureError, match='stream_interrupted'):
        engine.process(frame, t=final_t, observation_guard=guard)
    assert db.query(f'SELECT status FROM {table}') == [{'status': initial}]
    assert db.query('SELECT COUNT(*) n FROM notification_jobs') == [{'n': 0}]

    # The worker does this on the same thread in its finally block.
    engine.invalidate('stream_interrupted')
    assert db.query(f'SELECT status,review_reason FROM {table}') == [
        {'status': 'review', 'review_reason': 'stream_interrupted'}]
    if role == 'yellow_line':
        assert db.query('SELECT fixed_t FROM violations') == [{'fixed_t': None}]
    else:
        assert db.query('SELECT amount,exit_t,duration_sec FROM parkings') == [
            {'amount': None, 'exit_t': None, 'duration_sec': None}]
