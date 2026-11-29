from __future__ import annotations
from collections import defaultdict
import math
from dataclasses import dataclass, field

@dataclass
class PlateVote:
    text: str
    conf: float
    char_confs: list = field(default_factory=list)

@dataclass
class TemporalRecord:
    track_id: int
    votes: list = field(default_factory=list)

    def add(self, text: str | None, conf: float, char_confs=None):
        if text and math.isfinite(float(conf)) and 0 < float(conf) <= 1:
            self.votes.append(PlateVote(text, float(conf), list(char_confs or [])[:32]))
            self.votes = self.votes[-60:]

    def best(self) -> tuple[str | None, float, int]:
        if not self.votes:
            return None, 0.0, 0
        score = defaultdict(float)
        count = defaultdict(int)
        for v in self.votes:
            score[v.text] += v.conf
            count[v.text] += 1
        winner = max(score, key=score.get)
        total = sum(score.values())
        agreement = score[winner] / total if total else 0.0
        mean_conf = score[winner] / max(1, count[winner])
        final_conf = round(0.5 * agreement + 0.5 * mean_conf, 4)
        return winner, final_conf, count[winner]

class TemporalVoter:
    def __init__(self):
        self._records: dict[int, TemporalRecord] = {}

    def observe(self, track_id: int, text: str | None, conf: float, char_confs=None):
        rec = self._records.setdefault(track_id, TemporalRecord(track_id))
        rec.add(text, conf, char_confs)

    def result(self, track_id: int):
        rec = self._records.get(track_id)
        return rec.best() if rec else (None, 0.0, 0)

    def drop(self, track_id: int):
        self._records.pop(track_id, None)
