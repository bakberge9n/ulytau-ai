import cv2
import numpy as np

from backend.app import db
from backend.app.learning import retrain


def test_missing_trainer_cannot_mark_corrections_as_trained(app_state, monkeypatch, tmp_path):
    image = app_state.frames / "review.jpg"
    assert cv2.imwrite(str(image), np.zeros((24, 40, 3), dtype=np.uint8))
    cid = db.insert("corrections", {"source_table": "violations", "source_id": 1,
            "predicted": "", "corrected": "689 BAK 20", "conf": 0, "crop_path": str(image),
            "used_for_training": 0, "created_at": 100})
    monkeypatch.setattr(retrain, "MODELS_DIR", str(tmp_path / "models"))
    result = retrain.run_retrain(min_samples=1, dry_run=False)
    assert result["trained"] is False
    assert db.query("SELECT used_for_training FROM corrections WHERE id=?", (cid,))[0]["used_for_training"] == 0
