#!/usr/bin/env python3
"""Fixed UC3M-LP author-test subset: plate boxes only, no OCR or tuning.

Requires the verified subset described in docs/DATASETS.md. Images and per-image
predictions remain outside Git. Public reports contain aggregate metrics/hashes.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import importlib.metadata
import json
import math
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.evaluate_video_detectors import PLATE_MODEL, aggregate, match, plate_predictions, sha256


def width_group(box, width):
    ratio = (box[2] - box[0]) / width
    if ratio < .01:
        return 'lt_1_percent'
    if ratio < .03:
        return '1_to_lt_3_percent'
    if ratio < .06:
        return '3_to_lt_6_percent'
    return 'ge_6_percent'


def score(rows):
    result = aggregate(rows, complete_annotations=True)
    result['precision_against_supplied_annotations_at_iou_0_5'] = result.pop('precision_at_iou_0_5')
    return result


def run(dataset: Path, models: Path, output: Path, threads=2):
    dataset, models, output = dataset.resolve(), models.resolve(), output.resolve()
    if output.exists():
        raise ValueError('Choose a new report directory; do not overwrite completed experiments')
    manifest_file = dataset / 'files_manifest.json'
    manifest = json.loads(manifest_file.read_text())
    entries = {item['path']: item for item in manifest['files']}
    selected = sorted(path for path in entries if path.startswith('UC3M-LP/test/') and path.endswith('.jpg'))
    if len(selected) != 100:
        raise ValueError('This fixed protocol requires exactly the previously selected 100 author-test images')
    images = []
    for relative in selected:
        paths = [relative, str(Path(relative).with_suffix('.json'))]
        for path in paths:
            resolved = (dataset / path).resolve()
            if not resolved.is_relative_to(dataset) or sha256(resolved) != entries[path]['sha256']:
                raise ValueError('Dataset SHA256 verification failed')
        annotation = json.loads((dataset / paths[1]).read_text())
        width, height = annotation['imageWidth'], annotation['imageHeight']
        truth = []
        for plate in annotation['lps']:
            polygon = plate['poly_coord']
            if len(polygon) < 3 or any(len(p) != 2 or any(not math.isfinite(v) for v in p) for p in polygon):
                raise ValueError('Invalid annotated polygon')
            xs, ys = zip(*polygon)
            box = [min(xs), min(ys), max(xs), max(ys)]
            if not (0 <= box[0] < box[2] <= width and 0 <= box[1] < box[3] <= height):
                raise ValueError('Annotated plate outside image')
            truth.append({'class': 'plate', 'box': box, 'width_group': width_group(box, width)})
        images.append({'path': relative, 'width': width, 'height': height, 'ground_truth': truth})
    weights = {'vehicle': models / 'yolo11n.pt', 'plate': models / 'open-image-models' / PLATE_MODEL / 'yolo-v9-t-384-license-plates-end2end.onnx'}
    if any(not path.is_file() for path in weights.values()):
        raise ValueError('Verified local model files required')
    protocol = {
        'purpose': 'UC3M-LP fixed author-test subset plate-box evaluation; no training or OCR',
        'started_at': datetime.now(timezone.utc).isoformat(), 'device': 'cpu', 'threads': threads,
        'source': manifest['source'], 'license': manifest['license'], 'license_url': manifest['license_url'],
        'dataset_manifest_sha256': sha256(manifest_file),
        'selection_sha256': sha256(dataset / 'selection.json'),
        'subset': '100 author-test images previously selected by lowest SHA256 of ylg-uc3m-v1:<archive path>',
        'images': len(images), 'ground_truth_plates': sum(len(r['ground_truth']) for r in images),
        'vehicle_input': 640, 'vehicle_confidence': .35, 'plate_input': 384, 'plate_confidence': .4,
        'matching': 'confidence-ordered one-to-one plate boxes; IoU>=0.5; GT axis-aligned envelope of original polygon',
        'plate_modes': ['full_frame', 'detected_vehicle_crops'],
        'weights': {key: {'name': path.name, 'sha256': sha256(path)} for key, path in weights.items()},
        'packages': {name: importlib.metadata.version(name) for name in ('torch','fast-alpr','open-image-models','onnxruntime','opencv-python-headless')},
        'limitations': [
            'Partial masks make these annotations unsuitable for full-plate OCR exact-match; text is ignored entirely.',
            'Author test split and no exact/perceptual duplicate in downloaded subset do not prove unique vehicle identities or absence from pretrained model corpora.',
            'All plate proposals are evaluated; final OCR-based per-vehicle candidate selection, KZ validation, tracking and event decisions are not evaluated.',
            'Precision is relative to supplied annotations; unannotated visible plates would count as unmatched predictions.',
            'No target-camera, RTSP latency, event-accuracy or customer deployment claim.',
            'Concurrent CPU work may affect elapsed time; no hardware-capacity or throughput claim.',
        ],
    }
    output.mkdir(parents=True)
    (output / 'protocol.json').write_text(json.dumps(protocol, indent=2)+'\n')
    os.environ.update(ULYTAU_MODELS=str(models), YOLO_CONFIG_DIR=str(models/'ultralytics-settings'),
                      YOLO_AUTOINSTALL='false', ORT_DISABLE_TELEMETRY='1', OMP_NUM_THREADS=str(threads))
    import cv2
    import torch
    import onnxruntime as ort
    from backend.app.pipeline.alpr import configure_model_cache
    from backend.app.pipeline.detector import VehicleDetector
    from fast_alpr.default_detector import DefaultDetector
    torch.set_num_threads(threads)
    cv2.setNumThreads(1)
    ort.disable_telemetry_events()
    configure_model_cache()
    options = ort.SessionOptions()
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    vehicle = VehicleDetector(weights=str(weights['vehicle']), conf=.35, imgsz=640, device='cpu')
    if not vehicle.available:
        raise RuntimeError('Vehicle detector unavailable')
    plate = DefaultDetector(model_name=PLATE_MODEL, conf_thresh=.4,
                            providers=['CPUExecutionProvider'], sess_options=options)
    start = time.monotonic()
    rows = []
    for item in images:
        frame = cv2.imread(str(dataset / item['path']), cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION)
        if frame is None or frame.shape[:2] != (item['height'], item['width']):
            raise ValueError('Decoded image dimensions differ from original annotation')
        vehicles = vehicle.detect(frame)
        full = plate_predictions(plate, frame)
        cascade = []
        for candidate in vehicles:
            x1, y1, x2, y2 = map(int, candidate.xyxy)
            x1, y1, x2, y2 = max(0,x1), max(0,y1), min(item['width'],x2), min(item['height'],y2)
            crop = frame[y1:y2,x1:x2]
            if crop.size:
                cascade.extend(plate_predictions(plate, crop, (x1,y1)))
        row = {**item, 'vehicle_proposals': len(vehicles)}
        for mode, predictions in (('full_frame',full),('cascade',cascade)):
            row[mode+'_predictions'] = predictions
            row[mode] = match(predictions, item['ground_truth'])
        rows.append(row)
        if len(rows) % 10 == 0:
            print(json.dumps({'images_processed':len(rows),'total':len(images)}), flush=True)
    predictions_file = output/'predictions.jsonl'
    predictions_file.write_text(''.join(json.dumps(row, sort_keys=True)+'\n' for row in rows))
    summary = {mode:score([row[mode] for row in rows]) for mode in ('full_frame','cascade')}
    by_width = {}
    for group in ('lt_1_percent','1_to_lt_3_percent','3_to_lt_6_percent','ge_6_percent'):
        counts = {'ground_truth':0,'full_frame_matched':0,'cascade_matched':0}
        for row in rows:
            counts['ground_truth'] += sum(t['width_group']==group for t in row['ground_truth'])
            for mode in ('full_frame','cascade'):
                counts[mode+'_matched'] += sum(row['ground_truth'][m['ground_truth']]['width_group']==group for m in row[mode]['matches'])
        for mode in ('full_frame','cascade'):
            counts[mode+'_recall'] = counts[mode+'_matched']/counts['ground_truth'] if counts['ground_truth'] else None
        by_width[group] = counts
    report = {'status':'completed','protocol':protocol,'metrics':summary,'by_relative_plate_width':by_width,
              'elapsed_seconds':round(time.monotonic()-start,3),'finished_at':datetime.now(timezone.utc).isoformat(),
              'predictions_sha256':sha256(predictions_file)}
    (output/'report.json').write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps({'completed':True,'metrics':summary,'by_relative_plate_width':by_width}),flush=True)
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset',type=Path,required=True)
    parser.add_argument('--models',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--threads',type=int,default=2)
    args = parser.parse_args()
    if not 1 <= args.threads <= 4:
        parser.error('threads must be 1–4')
    run(args.dataset,args.models,args.output,args.threads)
