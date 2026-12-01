"""Back up SQLite, evidence and private raw settings; never export the .env file."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def file_sha256(path: Path) -> str:
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def create_backup(destination: Path, *, database: Path | None = None,
                  frames: Path | None = None, configuration: Path | None = None) -> dict:
    from backend.app import accounts, config
    source = Path(database or os.environ.get('ULYTAU_DB', config.PROJECT_ROOT / 'data' / 'ulytau.db')).resolve()
    frames_root = Path(frames or config.frames_path()).resolve()
    cfg_path = Path(configuration or config._CONFIG_PATH)
    if not source.is_file():
        raise ValueError('Existing database required; refusing to create an empty backup')
    # No overwrite, no implicit deletion of an old backup.
    destination.mkdir(parents=True, exist_ok=False, mode=0o700)
    snapshot = destination / 'ulytau.db'
    manifest = {'schema': 2, 'created_at': time.time(), 'database': 'ulytau.db', 'evidence': [],
                'missing_evidence': [], 'complete': False,
                'env_included': False, 'configuration_included': False,
                'configuration_sha256': None, 'account_hashes_included': False}
    with (closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as live,
          closing(sqlite3.connect(snapshot)) as target):
        live.backup(target)
        if target.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise ValueError('SQLite snapshot failed its integrity check')
        paths = []
        for table, columns in [('violations', ['shot_detect', 'shot_fix']),
                               ('zone_visits', ['shot_in', 'shot_out']),
                               ('parkings', ['shot_in', 'shot_out'])]:
            if target.execute('SELECT 1 FROM sqlite_master WHERE type=? AND name=?', ('table', table)).fetchone():
                for column in columns:
                    paths += [row[0] for row in target.execute(f'SELECT {column} FROM {table} WHERE {column} IS NOT NULL AND {column} != ?', ('',))]
        unique_paths = sorted(set(paths))
    os.chmod(snapshot, 0o600)
    for raw in unique_paths:
        original = Path(raw).resolve()
        try:
            relative = original.relative_to(frames_root)
        except ValueError:
            manifest['missing_evidence'].append({'reason': 'outside_frames_root'})
            continue
        if not original.is_file():
            manifest['missing_evidence'].append({'path': relative.as_posix(), 'reason': 'missing'})
            continue
        copy = destination / 'frames' / relative
        copy.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        shutil.copyfile(original, copy)
        os.chmod(copy, 0o600)
        manifest['evidence'].append({'path': relative.as_posix(), 'source_ref': raw, 'sha256': file_sha256(copy)})
    # Raw settings may contain password hashes and camera stream credentials.
    # Preserve one exact byte snapshot and checksum it; never expand ENV values.
    if cfg_path.is_file():
        configuration_bytes = cfg_path.read_bytes()
        configuration_raw = json.loads(configuration_bytes)
        managed = accounts.configuration_managed(configuration_raw)
        fd = os.open(destination / 'settings.json', os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(configuration_bytes)
            stream.flush()
            os.fsync(stream.fileno())
        manifest['configuration_included'] = True
        manifest['configuration_sha256'] = hashlib.sha256(configuration_bytes).hexdigest()
        manifest['account_hashes_included'] = managed
    manifest['database_sha256'] = file_sha256(snapshot)
    manifest['complete'] = not manifest['missing_evidence']
    manifest_path = destination / 'manifest.json'
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    os.chmod(manifest_path, 0o600)
    return manifest


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--destination', type=Path, required=True)
    args = ap.parse_args()
    try:
        manifest = create_backup(args.destination.resolve())
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f'Backup did not complete: {type(exc).__name__}', file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps({'complete': manifest['complete'], 'evidence_files': len(manifest['evidence']),
                      'missing_evidence': len(manifest['missing_evidence']), 'env_included': False,
                      'account_hashes_included': manifest['account_hashes_included'],
                      'private_configuration_included': manifest['configuration_included']}))
    raise SystemExit(0 if manifest['complete'] else 2)


if __name__ == '__main__':
    main()
