from __future__ import annotations
import time, os, json
from .active_learning import training_batch

MODELS_DIR = os.environ.get("ULYTAU_MODELS", "models")

def export_yolo_dataset(rows: list[dict], out_dir: str) -> int:
    raise NotImplementedError(
        "Текстовые исправления полного кадра не являются YOLO-разметкой. "
        "Нужны проверенные рамки номера, изображения и отдельная контрольная выборка.")

def run_retrain(min_samples: int = 200, dry_run: bool = True) -> dict:
    rows = training_batch(limit=5000)
    report = {"candidates": len(rows), "trained": False, "ts": time.time()}
    if len(rows) < min_samples:
        report["reason"] = f"накоплено {len(rows)}/{min_samples} правок — ждём"
        return report
    report["exported"] = 0
    report["reason"] = (
        "Автоматическое обучение по правкам оператора не настроено: нужны проверенные "
        "изображения/рамки и независимый набор оценки. Используйте воспроизводимый "
        "процесс из docs/CV_ACCEPTANCE.md; успешное обучение подтверждается артефактом и метриками.")
    return report

if __name__ == "__main__":
    print(json.dumps(run_retrain(dry_run=True), ensure_ascii=False, indent=2))
