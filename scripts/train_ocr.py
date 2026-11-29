#!/usr/bin/env python3
"""Fine-tune a real pretrained FastPlateOCR CCT using train/validation only.

The fixed test CSV is never opened here. Checkpoints are selected by validation
exact accuracy, then CER. Region classification is removed because Kazakhstan
is absent from this pretrained region vocabulary; no fabricated region targets.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import time
from datetime import datetime, timezone
from importlib.metadata import version

os.environ["KERAS_BACKEND"] = "torch"
os.environ["ORT_DISABLE_TELEMETRY"] = "1"
os.environ["NO_ALBUMENTATIONS_UPDATE"] = "1"

from evaluate_ocr import digest, read_split, save_json, summarize


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split-dir", type=Path, required=True)
    parser.add_argument("--pretrained", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--epochs", type=int, default=8)
    parser.add_argument("--batch-size", type=int, default=64)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--learning-rate", type=float, default=3e-5)
    parser.add_argument("--patience", type=int, default=3)
    parser.add_argument("--max-seconds", type=int, default=2400)
    parser.add_argument("--seed", type=int, default=20261129)
    args = parser.parse_args(argv)
    if min(args.epochs, args.batch_size, args.threads, args.patience, args.max_seconds) < 1:
        parser.error("Positive training/resource parameters required")
    args.output.mkdir(parents=True, exist_ok=False)
    protocol = {
        "status": "initializing", "started_at": datetime.now(timezone.utc).isoformat(),
        "task": "KZ_OCR_fine_tuning", "keras_backend": "torch", "device": "cpu",
        "test_split_opened_for_training_or_selection": False,
        "selection": "Validation normalized exact accuracy; ties choose lower CER; earlier epoch if both tie.",
        "pretrained_sha256": digest(args.pretrained), "input_config_sha256": digest(args.config),
        "dataset_manifest_sha256": digest(args.split_dir / "manifest.json"),
        "epochs_limit": args.epochs, "patience": args.patience, "max_training_seconds": args.max_seconds,
        "batch_size": args.batch_size, "cpu_threads": args.threads, "seed": args.seed,
        "learning_rate": args.learning_rate, "optimizer": "AdamW", "weight_decay": 1e-4,
        "label_smoothing": 0.01, "gradient_global_clipnorm": 1.0,
        "augmentation": {"affine_probability": 0.35, "scale": [0.96, 1.04],
                         "translate_percent": [-0.025, 0.025], "rotate_degrees": [-3, 3],
                         "brightness_contrast_probability": 0.4, "brightness_limit": 0.1,
                         "contrast_limit": 0.12, "gaussian_blur_3_probability": 0.08},
        "versions": {n: version(n) for n in ["torch", "keras", "fast-plate-ocr", "albumentations", "numpy", "onnxruntime"]},
        "customer_deployment_validated": False,
    }
    save_json(args.output / "protocol.json", protocol)

    import numpy as np
    import torch
    import keras
    import albumentations as A
    import yaml
    import fast_plate_ocr.train.model.layers  # register official custom layers
    from fast_plate_ocr.core.process import read_and_resize_plate_image, postprocess_output
    from fast_plate_ocr.inference.config import PlateConfig
    torch.set_num_threads(args.threads)
    torch.set_num_interop_threads(1)
    keras.utils.set_random_seed(args.seed)

    train, manifest = read_split(args.split_dir, "train")
    val, _ = read_split(args.split_dir, "val")
    # Defense against an incorrectly prepared manifest, without touching test.
    for key in ("plate_text", "group_id", "sha256"):
        if {r[key] for r in train} & {r[key] for r in val}:
            raise ValueError(f"Train/validation leakage in {key}")
    config_data = yaml.safe_load(args.config.read_text(encoding="utf-8"))
    config_data["plate_regions"] = None
    output_config = args.output / "plate_config.yaml"
    output_config.write_text(yaml.safe_dump(config_data, sort_keys=False), encoding="utf-8")
    config = PlateConfig.from_yaml(output_config)
    shutil.copy(args.split_dir / "LICENSE_DATASET.txt", args.output / "LICENSE_DATASET.txt")
    save_json(args.output / "dataset_manifest.json", manifest)
    alphabet = {ch: index for index, ch in enumerate(config.alphabet)}

    def preload(rows):
        images, targets = [], []
        for row in rows:
            images.append(read_and_resize_plate_image(
                row["image_path"], config.img_height, config.img_width,
                image_color_mode=config.image_color_mode,
                keep_aspect_ratio=config.keep_aspect_ratio,
                interpolation_method=config.interpolation,
                padding_color=config.padding_color))
            text = row["plate_text"]
            if len(text) > config.max_plate_slots or any(ch not in alphabet for ch in text):
                raise ValueError("Unsupported target; never truncate training labels")
            targets.append([alphabet[ch] for ch in text.ljust(config.max_plate_slots, config.pad_char)])
        return np.stack(images), np.eye(len(alphabet), dtype=np.float32)[np.asarray(targets)]

    x_train, y_train = preload(train)
    x_val, _ = preload(val)
    print(json.dumps({"stage": "data_ready", "train": len(train), "validation": len(val),
                      "pixel_bytes": x_train.nbytes + x_val.nbytes}), flush=True)
    base = keras.models.load_model(args.pretrained, compile=False)
    output = base.output["plate"] if isinstance(base.output, dict) else base.output
    model = keras.Model(base.inputs, output, name="CCT_XS_KZ_OCR")
    model.compile(optimizer=keras.optimizers.AdamW(learning_rate=args.learning_rate, weight_decay=1e-4,
                                                  global_clipnorm=1.0),
                  loss=keras.losses.CategoricalCrossentropy(label_smoothing=0.01),
                  jit_compile=False)
    transform = A.Compose([
        A.Affine(scale=(0.96, 1.04), translate_percent=(-0.025, 0.025), rotate=(-3, 3), p=0.35),
        A.RandomBrightnessContrast(brightness_limit=0.1, contrast_limit=0.12, p=0.4),
        A.GaussianBlur(blur_limit=(3, 3), p=0.08)], seed=args.seed)

    class Dataset(keras.utils.PyDataset):
        def __init__(self):
            super().__init__(workers=1, use_multiprocessing=False, max_queue_size=2)
            self.rng = np.random.default_rng(args.seed)
            self.order = self.rng.permutation(len(train))

        def __len__(self):
            return (len(train) + args.batch_size - 1) // args.batch_size

        def __getitem__(self, index):
            indexes = self.order[index * args.batch_size:(index + 1) * args.batch_size]
            return np.stack([transform(image=x_train[i])["image"] for i in indexes]), y_train[indexes]

        def on_epoch_end(self):
            self.order = self.rng.permutation(len(train))

    def validation_metrics():
        output = model.predict(x_val, batch_size=args.batch_size, verbose=0)
        predictions = postprocess_output(output, config.max_plate_slots, config.alphabet,
                                         config.pad_char, return_confidence=True)
        return summarize(val, [p.plate for p in predictions],
                         [float(np.mean(p.char_probs)) for p in predictions])[0]

    def checkpoint(name):
        temporary = args.output / (name + ".tmp.keras")
        model.save(temporary)
        temporary.replace(args.output / (name + ".keras"))

    initial = validation_metrics()
    checkpoint("best")
    history = [{"epoch": 0, "validation": initial, "kind": "pretrained_plate_head"}]
    save_json(args.output / "history.json", history)
    print(json.dumps({"epoch": 0, "validation_exact": initial["normalized_exact_accuracy"],
                      "validation_cer": initial["character_error_rate"]}), flush=True)
    started = time.monotonic()
    state = {"best_epoch": 0, "best_score": (initial["normalized_exact_accuracy"], -initial["character_error_rate"]),
             "epochs_without_improvement": 0}

    class ValidationCheckpoint(keras.callbacks.Callback):
        def on_epoch_begin(self, epoch, logs=None):
            self.epoch_started = time.monotonic()

        def on_epoch_end(self, epoch, logs=None):
            metrics = validation_metrics()
            score = (metrics["normalized_exact_accuracy"], -metrics["character_error_rate"])
            improved = score > state["best_score"]
            if improved:
                checkpoint("best")
                state.update(best_epoch=epoch + 1, best_score=score, epochs_without_improvement=0)
            else:
                state["epochs_without_improvement"] += 1
            checkpoint("last")
            record = {"epoch": epoch + 1, "training_loss": float(logs.get("loss", 0)),
                      "seconds": time.monotonic() - self.epoch_started,
                      "validation": metrics, "selected": improved}
            history.append(record)
            save_json(args.output / "history.json", history)
            save_json(args.output / "progress.json", {"best_epoch": state["best_epoch"],
                       "completed_epoch": epoch + 1, "best_checkpoint_sha256": digest(args.output / "best.keras"),
                       "elapsed_seconds": time.monotonic() - started})
            print(json.dumps({"epoch": epoch + 1, "loss": record["training_loss"],
                              "validation_exact": metrics["normalized_exact_accuracy"],
                              "validation_cer": metrics["character_error_rate"],
                              "seconds": record["seconds"], "selected": improved}), flush=True)
            if state["epochs_without_improvement"] >= args.patience or time.monotonic() - started >= args.max_seconds:
                self.model.stop_training = True

    protocol.update(status="training", train_samples=len(train), validation_samples=len(val),
                    trainable_parameters=model.count_params())
    save_json(args.output / "protocol.json", protocol)
    model.fit(Dataset(), epochs=args.epochs, callbacks=[ValidationCheckpoint(), keras.callbacks.TerminateOnNaN()],
              verbose=0, shuffle=False)
    protocol.update(status="exporting", training_seconds=time.monotonic() - started, best_epoch=state["best_epoch"])
    save_json(args.output / "protocol.json", protocol)
    from export_ocr import export_candidate
    export_candidate(args.output, args.split_dir, args.threads)


if __name__ == "__main__":
    main()
