from __future__ import annotations
from dataclasses import dataclass, field
from enum import Enum

class VState(str, Enum):
    MOVING = "moving"
    DWELLING = "dwelling"
    DETECTED = "detected"
    CURED = "cured"
    FIXED = "fixed"
    REVIEW = "review"

@dataclass
class TrackState:
    track_id: int
    state: VState = VState.MOVING
    zone_entered_t: float | None = None
    detected_t: float | None = None
    fixed_t: float | None = None
    cleared_t: float | None = None
    events: list = field(default_factory=list)
    first_in_zone_t: float | None = None
    moved_during_cure: bool = False

def update_track(ts: TrackState, in_zone: bool, stationary: bool, t: float,
                 thr_n: int, cure: int) -> list[dict]:
    new_events: list[dict] = []

    # CURED describes the completed episode, not a permanent exemption for this
    # tracker ID. A later stop must start a fresh dwell and grace period.
    if ts.state == VState.CURED:
        ts.state = VState.MOVING
        ts.zone_entered_t = None
        ts.detected_t = None
        ts.fixed_t = None
        ts.cleared_t = None
        ts.moved_during_cure = False

    # An exit first seen after the deadline leaves the deadline unobserved.
    if not in_zone:
        if ts.state == VState.DETECTED:
            if ts.detected_t is not None and t - ts.detected_t <= cure:
                ts.state = VState.CURED
                ts.cleared_t = t
                new_events.append({"type": "cured", "track_id": ts.track_id, "t": t})
            else:
                ts.state = VState.REVIEW
                new_events.append({"type": "review", "track_id": ts.track_id, "t": t})
        elif ts.state in (VState.DWELLING,):
            ts.state = VState.MOVING
            ts.zone_entered_t = None
        elif ts.state == VState.FIXED:
            ts.state = VState.MOVING
            ts.zone_entered_t = None
        return new_events

    if not stationary:
        if ts.state == VState.DWELLING:
            ts.state = VState.MOVING
            ts.zone_entered_t = None
        return new_events

    if ts.state == VState.MOVING:
        ts.state = VState.DWELLING
        ts.zone_entered_t = t
        ts.detected_t = None
        ts.fixed_t = None
        ts.cleared_t = None
        ts.moved_during_cure = False

    if ts.state == VState.DWELLING:
        entered = ts.zone_entered_t if ts.zone_entered_t is not None else t
        dwell = t - entered
        if dwell >= thr_n:
            ts.state = VState.DETECTED
            ts.detected_t = t
            new_events.append({"type": "detected", "track_id": ts.track_id, "t": t,
                               "dwell": dwell})
    elif ts.state == VState.DETECTED:
        detected = ts.detected_t if ts.detected_t is not None else t
        if t - detected >= cure:
            ts.state = VState.FIXED
            ts.fixed_t = t
            new_events.append({"type": "fixed", "track_id": ts.track_id, "t": t,
                               "detected_t": ts.detected_t})

    return new_events
