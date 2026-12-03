"""Minimal opt-in feedback for an assistant response, without message content."""
from collections import OrderedDict
import secrets
import threading
import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from . import db


class Feedback(BaseModel):
    model_config = ConfigDict(extra="forbid")
    receipt: str = Field(pattern=r"^[A-Za-z0-9_-]{32}$")
    rating: Literal["helpful", "unhelpful", "incorrect_data", "action_missing"]


_pending = OrderedDict()
_lock = threading.Lock()
_TTL = 1800
_MAX_PENDING = 1024
RETENTION_SECONDS = 90 * 86400


def offer(actor, mode, actions, outcome, elapsed, *, model_id="builtin", instructions_version=""):
    receipt = secrets.token_urlsafe(24)
    started = time.monotonic()
    with _lock:
        _pending[receipt] = (started, actor, mode, ",".join(actions), outcome, round(elapsed * 1000),
                             model_id, instructions_version)
        while len(_pending) > _MAX_PENDING or started - next(iter(_pending.values()))[0] >= _TTL:
            _pending.popitem(last=False)
    return receipt


def submit(actor, feedback):
    with _lock:
        entry = _pending.get(feedback.receipt)
    if entry is None or entry[1] != actor or time.monotonic() - entry[0] >= _TTL:
        return False
    _, _, mode, actions, outcome, latency, model_id, instructions_version = entry
    now = time.time()
    with db.conn() as connection:
        connection.execute("DELETE FROM assistant_feedback WHERE created_t < ?", (now - RETENTION_SECONDS,))
        connection.execute("INSERT OR IGNORE INTO assistant_feedback "
                           "(receipt,mode,actions,outcome,latency_ms,rating,created_t,model_id,instructions_version) "
                           "VALUES(?,?,?,?,?,?,?,?,?)",
                           (feedback.receipt, mode, actions, outcome, latency, feedback.rating, now, model_id, instructions_version))
    return True
