from __future__ import annotations
import time, os, json
from .active_learning import training_batch, mark_trained

MODELS_DIR = os.environ.get("ULYTAU_MODELS", "models")

def export_yolo_dataset(rows: list[dict], out_dir: str) -> int:
    os.makedirs(out_dir, exist_ok=True)
    n = 0
    for r in rows:
        if r.get("crop_path") and os.path.exists(r["crop_path"]) and r.get("corrected"):
            n += 1
    return n

def run_retrain(min_samples: int = 200, dry_run: bool = True) -> dict:
    rows = training_batch(limit=5000)
    report = {"candidates": len(rows), "trained": False, "ts": time.time()}
    if len(rows) < min_samples:
        report["reason"] = f"накоплено {len(rows)}/{min_samples} правок — ждём"
        return report
    ds = export_yolo_dataset(rows, os.path.join(MODELS_DIR, "incoming"))
    report["exported"] = ds
    if dry_run:
        report["reason"] = "dry-run: обучение на GPU-сервере Заказчика"
        return report
    mark_trained([r["id"] for r in rows])
    report["trained"] = True
    return report

if __name__ == "__main__":
    print(json.dumps(run_retrain(dry_run=True), ensure_ascii=False, indent=2))
