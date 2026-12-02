"""Bounded live acquisition, independent of inference; never used for files.

Timestamps are application read-completion times, not camera exposure times.
The reader exclusively owns read/release to avoid OpenCV teardown races.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import threading
import time
from typing import Any, Callable


class LiveCaptureError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class CapturedFrame:
    sequence: int
    frame: Any
    received_monotonic: float


class LatestFrameCapture:
    """Continuously drain capture into one slot, replacing unconsumed frames.

    A disconnect discards the pending slot. It must not be replayed into a
    business timer after continuity has been lost. ``close`` never calls
    ``release`` from the consumer thread; codec read timeout bounds shutdown.
    """

    def __init__(self, capture, *, clock: Callable[[], float] = time.monotonic):
        self._capture = capture
        self._clock = clock
        self._condition = threading.Condition()
        self._stop = threading.Event()
        self._latest: CapturedFrame | None = None
        self._consumed_sequence = 0
        self._consumed_monotonic: float | None = None
        self._sequence = 0
        self._first_received: float | None = None
        self._last_received: float | None = None
        self._dropped = 0
        self._state = 'starting'
        self._failure: str | None = None
        self._thread: threading.Thread | None = None

    def start(self):
        if self._thread is not None:
            raise RuntimeError('Capture is already started')
        self._thread = threading.Thread(target=self._read, name='live-frame-reader', daemon=True)
        self._thread.start()
        return self

    def _read(self):
        last_received = None
        try:
            while not self._stop.is_set():
                ok, frame = self._capture.read()
                if self._stop.is_set():
                    break
                if not ok or frame is None:
                    self._fail('stream_interrupted')
                    return
                received = self._clock()
                if (not math.isfinite(received)
                        or (last_received is not None and received < last_received)):
                    self._fail('invalid_clock')
                    return
                last_received = received
                with self._condition:
                    if self._latest and self._latest.sequence > self._consumed_sequence:
                        self._dropped += 1
                    self._sequence += 1
                    if self._first_received is None:
                        self._first_received = received
                    self._last_received = received
                    self._latest = CapturedFrame(self._sequence, frame, received)
                    self._state = 'running'
                    self._condition.notify_all()
        except Exception:
            # Native exception text may contain a private source URL.
            self._fail('stream_interrupted')
        finally:
            try:
                self._capture.release()
            except Exception:
                self._fail('stream_interrupted')
            finally:
                with self._condition:
                    self._latest = None
                    if self._failure is None:
                        self._state = 'stopped'
                    self._condition.notify_all()

    def _fail(self, code: str):
        with self._condition:
            self._failure = code
            self._state = 'interrupted'
            self._latest = None
            self._condition.notify_all()

    def _check(self, packet: CapturedFrame, max_age: float):
        if self._failure is not None:
            raise LiveCaptureError(self._failure)
        if self._stop.is_set() or self._state == 'stopped':
            raise LiveCaptureError('stream_interrupted')
        age = self._clock() - packet.received_monotonic
        if not math.isfinite(age) or age < 0:
            raise LiveCaptureError('invalid_clock')
        if age > max_age:
            raise LiveCaptureError('stale_frame')

    def assert_fresh(self, packet: CapturedFrame, *, max_age: float):
        """Also called after model inference, before event decisions commit."""
        with self._condition:
            self._check(packet, max_age)

    def next_frame(self, *, after_sequence: int = 0, not_before: float = 0.0,
                   max_age: float = 2.0, timeout: float = 10.0) -> CapturedFrame:
        if not math.isfinite(max_age) or max_age <= 0 or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('Capture timing limits must be positive and finite')
        deadline = self._clock() + timeout
        with self._condition:
            while True:
                if self._failure is not None:
                    raise LiveCaptureError(self._failure)
                if self._stop.is_set() or self._state == 'stopped':
                    raise LiveCaptureError('stream_interrupted')
                now = self._clock()
                if not math.isfinite(now):
                    raise LiveCaptureError('invalid_clock')
                packet = self._latest
                # Monotonic clocks may return equal consecutive values (notably
                # Windows Python 3.12). Keep the newest frame within that tick,
                # but deliver at most one observation per timestamp. Never add
                # an artificial epsilon that would advance a business timer.
                if (packet and packet.sequence > after_sequence and now >= not_before
                        and (self._consumed_monotonic is None
                             or packet.received_monotonic > self._consumed_monotonic)):
                    self._check(packet, max_age)
                    self._consumed_sequence = packet.sequence
                    self._consumed_monotonic = packet.received_monotonic
                    return packet
                remaining = deadline - now
                if remaining <= 0:
                    raise LiveCaptureError('stale_frame')
                wait_for = min(remaining, not_before - now) if now < not_before else remaining
                self._condition.wait(timeout=wait_for)

    def metrics(self) -> dict:
        with self._condition:
            elapsed = (self._last_received - self._first_received
                       if self._first_received is not None else 0)
            return {'capture_state': self._state, 'dropped_frames': self._dropped,
                    'received_frames': self._sequence,
                    'input_fps': (self._sequence - 1) / elapsed if elapsed > 0 else None}

    def close(self, *, timeout: float = 11.0) -> bool:
        self._stop.set()
        with self._condition:
            self._condition.notify_all()
        if self._thread is None:
            return True
        self._thread.join(timeout=timeout)
        return not self._thread.is_alive()
