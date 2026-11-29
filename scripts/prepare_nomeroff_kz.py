#!/usr/bin/env python3
"""Verify and prepare a group-disjoint OCR experiment from licensed public data.

Downloads are deliberately separate. This script only reads the two specified
public archives and writes local research data, never production configuration.
"""
from __future__ import annotations

import argparse
import collections
import csv
import hashlib
import io
import json
from pathlib import Path
import re
import zipfile

from PIL import Image


ARCHIVES = {
    "2019": "8da114bb19f73e1a03caf4e8437c0cc3dbb1a2bdc1644fae17f37ee90b3434cc",
    "2022": "352fa960d58207ee6a2912d6e87f458e433dc37ca8404cf8ec4fa5dc02abbf76",
}
SEED = "yellow-line-kz-group-v1"
NEAR_DISTANCE = 8


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def member_map(archive: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    result = {}
    for member in archive.infolist():
        if member.is_dir():
            continue
        parts = Path(member.filename).parts
        if len(parts) < 2 or any(part in ("..", ".") for part in parts):
            raise ValueError("Unsafe archive member")
        name = "/".join(parts[1:])
        if name in result:
            raise ValueError("Duplicate archive member")
        result[name] = member
    return result


class Groups:
    def __init__(self, count: int):
        self.parent = list(range(count))

    def root(self, value: int) -> int:
        while self.parent[value] != value:
            self.parent[value] = self.parent[self.parent[value]]
            value = self.parent[value]
        return value

    def join(self, left: int, right: int) -> None:
        a, b = self.root(left), self.root(right)
        if a != b:
            self.parent[max(a, b)] = min(a, b)


class NearHashes:
    """BK tree with exact Hamming-distance searches, not approximate neighbors."""

    def __init__(self):
        self.tree = None

    def neighbors(self, value: int, radius: int):
        pending = [self.tree] if self.tree else []
        while pending:
            node = pending.pop()
            distance = (value ^ node[0]).bit_count()
            if distance <= radius:
                yield node[1]
            pending.extend(
                child for edge, child in node[2].items()
                if distance - radius <= edge <= distance + radius
            )

    def add(self, value: int, index: int) -> None:
        if self.tree is None:
            self.tree = (value, index, {})
            return
        node = self.tree
        while True:
            distance = (value ^ node[0]).bit_count()
            if distance == 0:
                return
            if distance not in node[2]:
                node[2][distance] = (value, index, {})
                return
            node = node[2][distance]


def difference_hash(image: Image.Image) -> int:
    small = image.convert("L").resize((17, 16), Image.Resampling.LANCZOS)
    pixels = small.tobytes()
    value = 0
    for row in range(16):
        for column in range(16):
            index = row * 17 + column
            value = (value << 1) | (pixels[index] > pixels[index + 1])
    return value


def prepare(archive_2019: Path, audit_2022: Path, output: Path) -> dict:
    for year, path in (("2019", archive_2019), ("2022", audit_2022)):
        if file_digest(path) != ARCHIVES[year]:
            raise ValueError(f"The {year} archive SHA256 does not match the recorded public release")
    output.mkdir(parents=True, exist_ok=True)
    records, excluded = [], []
    with zipfile.ZipFile(archive_2019) as old, zipfile.ZipFile(audit_2022) as new:
        old_members, new_members = member_map(old), member_map(new)
        license_bytes = old.read(old_members["license.txt"])
        if b"Creative Commons Attribution 4.0" not in license_bytes:
            raise ValueError("Expected dataset license is missing")
        (output / "LICENSE_DATASET.txt").write_bytes(license_bytes)
        for name in sorted(old_members):
            if not name.endswith(".json"):
                continue
            annotation = json.loads(old.read(old_members[name]))
            audit = json.loads(new.read(new_members[name]))
            text = annotation.get("description", "")
            reason = None
            if not isinstance(text, str) or not re.fullmatch(r"[A-Z0-9]{6,8}", text):
                reason = "unsupported_or_missing_raw_label"
            elif text != audit.get("description"):
                reason = "label_changed_in_later_release"
            elif audit.get("moderation", {}).get("isModerated") != 1:
                reason = "later_annotation_not_moderated"
            if reason:
                excluded.append({"annotation": name, "reason": reason})
                continue
            image_name = name.replace("/ann/", "/img/")[:-5] + ".png"
            data = old.read(old_members[image_name])
            if data != new.read(new_members[image_name]):
                raise ValueError("The audited image differs between releases")
            with Image.open(io.BytesIO(data)) as image:
                image.load()
                rgb = image.convert("RGB")
                size = rgb.size
                pixel_hash = digest(f"RGB:{size}:".encode() + rgb.tobytes())
                dhash = difference_hash(rgb)
            relative = Path("images") / image_name
            destination = output / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists() and destination.read_bytes() != data:
                raise ValueError("Output contains a different image; choose a fresh directory")
            destination.write_bytes(data)
            stem = Path(name).stem
            # Numeric listing/image IDs are inferred from the original filename.
            # This does not invent a camera/scene ID where none was supplied.
            match = re.match(r"^(\d{7,})(?:[-.]|$)", stem)
            source_group = "source:" + match[1] if match else "file:" + stem
            records.append({
                "image_path": str(destination.resolve()),
                "relative_image_path": relative.as_posix(),
                "plate_text": text,
                "raw_plate_text": text,
                "original_split": name.split("/", 1)[0],
                "source_group": source_group,
                "annotation": name,
                "sha256": digest(data),
                "pixel_sha256": pixel_hash,
                "dhash256": f"{dhash:064x}",
                "width": size[0], "height": size[1],
            })

    groups = Groups(len(records))
    lookups = {key: {} for key in ("plate_text", "source_group", "sha256", "pixel_sha256")}
    tree = NearHashes()
    near_edges = 0
    for index, record in enumerate(records):
        for key, lookup in lookups.items():
            value = record[key]
            if value in lookup:
                groups.join(index, lookup[value])
            else:
                lookup[value] = index
        value = int(record["dhash256"], 16)
        for neighbor in tree.neighbors(value, NEAR_DISTANCE):
            groups.join(index, neighbor)
            near_edges += 1
        tree.add(value, index)

    components = collections.defaultdict(list)
    for index in range(len(records)):
        components[groups.root(index)].append(index)
    conflicting_pixels = collections.defaultdict(set)
    for record in records:
        conflicting_pixels[record["pixel_sha256"]].add(record["plate_text"])
    conflict_hashes = {key for key, labels in conflicting_pixels.items() if len(labels) > 1}
    accepted = []
    for indices in components.values():
        group_id = digest("\n".join(sorted(records[i]["annotation"] for i in indices)).encode())
        score = int(digest((SEED + ":" + group_id).encode())[:8], 16) / 2**32
        split = "train" if score < 0.8 else "val" if score < 0.9 else "test"
        for index in indices:
            record = records[index]
            if record["pixel_sha256"] in conflict_hashes:
                excluded.append({"annotation": record["annotation"], "reason": "identical_pixels_conflicting_labels"})
                continue
            record.update({"group_id": group_id, "split": split})
            accepted.append(record)

    accepted.sort(key=lambda row: row["annotation"])
    with (output / "records.jsonl").open("w", encoding="utf-8") as handle:
        for record in accepted:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    counts = collections.Counter(record["split"] for record in accepted)
    for split in ("train", "val", "test"):
        with (output / f"{split}.csv").open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=["image_path", "plate_text", "group_id", "sha256"])
            writer.writeheader()
            writer.writerows({key: record[key] for key in writer.fieldnames} for record in accepted if record["split"] == split)
    (output / "excluded.json").write_text(json.dumps(excluded, indent=2), encoding="utf-8")
    metadata = {
        "dataset": "AUTO.RIA Numberplate OCR KZ Dataset 2019-04-26",
        "source_url": "https://github.com/ria-com/nomeroff-net",
        "download_url": "https://nomeroff.net.ua/datasets/autoriaNumberplateOcrKz-2019-04-26.zip",
        "license": "CC-BY-4.0", "license_file": "LICENSE_DATASET.txt",
        "attribution": "Habr.com community; @pan_danil and @tolegen95; published by AUTO.RIA / Nomeroff Net",
        "archives_sha256": ARCHIVES, "split_seed": SEED,
        "split_proportions": {"train": 0.8, "val": 0.1, "test": 0.1},
        "split_counts": dict(counts), "accepted_count": len(accepted),
        "excluded_count": len(excluded),
        "excluded_reasons": dict(collections.Counter(row["reason"] for row in excluded)),
        "group_count": len({record["group_id"] for record in accepted}),
        "largest_component": max(map(len, components.values()), default=0),
        "near_duplicate_edges": near_edges, "near_duplicate_method": "dHash 256 bits, Hamming <= 8, exact BK-tree search",
        "group_rules": ["identical raw plate text", "inferred source image/listing ID", "identical file SHA256", "identical decoded RGB pixels", "perceptual neighbor"],
        "label_normalization": "Identity only. Original labels already uppercase ASCII A-Z and 0-9; no transliteration, guessed text, regex correction, or pseudo-labels.",
        "portable_split_sha256": digest("\n".join(
            json.dumps({key: record[key] for key in ["relative_image_path", "plate_text", "split", "group_id", "sha256"]}, sort_keys=True)
            for record in accepted
        ).encode()),
        "limitations": ["OCR crops only; no vehicle/plate detection ground truth or event timings", "Camera and sequence IDs absent; grouping cannot prove scene independence", "Public data may overlap pretrained model training data; this is not a proven unseen benchmark", "Perceptual hashing does not detect every possible transformed duplicate", "Historic Kazakhstan formats include 6, 7 and 8 characters; format gate is a separate metric"],
        "files_sha256": {name: file_digest(output / name) for name in ["records.jsonl", "train.csv", "val.csv", "test.csv", "LICENSE_DATASET.txt", "excluded.json"]},
    }
    (output / "manifest.json").write_text(json.dumps(metadata, indent=2, ensure_ascii=False), encoding="utf-8")
    return metadata


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True, help="Licensed 2019 ZIP")
    parser.add_argument("--audit-archive", type=Path, required=True, help="2022 ZIP, used only to exclude revised/unmoderated annotations")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = prepare(args.archive, args.audit_archive, args.output)
    print(json.dumps({key: result[key] for key in ["accepted_count", "excluded_count", "split_counts", "group_count", "largest_component", "near_duplicate_edges"]}, indent=2))


if __name__ == "__main__":
    main()
