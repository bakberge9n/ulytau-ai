from __future__ import annotations
import time
from .. import db

def register_candidate(source_table: str, source_id: int, predicted: str | None,
                       conf: float, crop_path: str | None) -> int:
    return db.insert("corrections", {
        "source_table": source_table, "source_id": source_id,
        "predicted": predicted or "", "corrected": "", "conf": conf,
        "crop_path": crop_path or "", "used_for_training": 0, "created_at": time.time(),
    })

def apply_operator_correction(correction_id: int, corrected_plate: str) -> None:
    db.update("corrections", correction_id, {"corrected": corrected_plate})

def training_batch(limit: int = 500) -> list[dict]:
    return db.query(
        "SELECT * FROM corrections WHERE corrected!='' AND used_for_training=0 "
        "ORDER BY created_at LIMIT ?", (limit,))

def mark_trained(ids: list[int]) -> None:
    for i in ids:
        db.update("corrections", i, {"used_for_training": 1})

def stats() -> dict:
    rows = db.query("SELECT "
                    "SUM(corrected!='') AS labeled, "
                    "SUM(corrected='' ) AS pending, "
                    "SUM(used_for_training) AS trained, COUNT(*) AS total FROM corrections")
    return rows[0] if rows else {"labeled": 0, "pending": 0, "trained": 0, "total": 0}
