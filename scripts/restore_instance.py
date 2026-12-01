"""Restore a verified backup into a NEW instance directory without overwriting."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.backup_instance import file_sha256


def restore_backup(backup: Path, destination: Path, *, stored_frames_root: str | None = None) -> dict:
    backup, destination = backup.resolve(), destination.resolve()
    if stored_frames_root is not None and not PurePosixPath(stored_frames_root).is_absolute():
        raise ValueError('Container evidence root must be an absolute POSIX path')
    if destination.exists():
        raise FileExistsError('Destination already exists; nothing was overwritten')
    manifest = json.loads((backup / 'manifest.json').read_text(encoding='utf-8'))
    if (not isinstance(manifest, dict) or type(manifest.get('schema')) is not int
            or manifest['schema'] not in (1, 2) or manifest.get('complete') is not True):
        raise ValueError('Only complete version-1 or version-2 backups can be restored')
    if file_sha256(backup / 'ulytau.db') != manifest.get('database_sha256'):
        raise ValueError('Database backup checksum mismatch')
    verified = []
    for entry in manifest.get('evidence', []):
        relative = PurePosixPath(entry['path'])
        if relative.is_absolute() or '..' in relative.parts or '\\' in entry['path'] or ':' in entry['path']:
            raise ValueError('Unsafe evidence backup path')
        source = (backup / 'frames' / str(relative)).resolve()
        if not source.is_relative_to(backup / 'frames'):
            raise ValueError('Evidence backup leaves frames directory')
        if file_sha256(source) != entry['sha256'] or not isinstance(entry.get('source_ref'), str):
            raise ValueError('Evidence backup checksum/reference mismatch')
        verified.append((entry['source_ref'], source, str(relative)))
    configuration_bytes = None
    accounts_restored = False
    sessions_revoked = 0
    if manifest.get('configuration_included'):
        from backend.app import accounts
        # Verify and retain the same bytes which will be used for restoration;
        # a later file replacement must not change the validated account store.
        configuration_bytes = (backup / 'settings.json').read_bytes()
        configuration_raw = json.loads(configuration_bytes)
        if manifest['schema'] == 1 and isinstance(configuration_raw, dict) and 'accounts' in configuration_raw:
            raise ValueError('Legacy backup cannot restore managed accounts; create a version-2 backup')
        recorded = manifest.get('configuration_sha256')
        actual = hashlib.sha256(configuration_bytes).hexdigest()
        if manifest['schema'] == 2 or recorded is not None:
            if not isinstance(recorded, str) or recorded != actual:
                raise ValueError('Configuration backup checksum mismatch')
        accounts_restored = accounts.configuration_managed(configuration_raw)
        if manifest['schema'] == 2 and manifest.get('account_hashes_included') is not accounts_restored:
            raise ValueError('Account backup metadata mismatch')
        sessions_revoked = accounts.revoke_restored_sessions(configuration_raw)
        if accounts_restored:
            configuration_bytes = (json.dumps(configuration_raw, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    elif manifest['schema'] == 2 and (manifest.get('configuration_sha256') is not None
                                     or manifest.get('account_hashes_included') is not False):
        raise ValueError('Configuration backup metadata mismatch')
    destination.mkdir(parents=True, exist_ok=False, mode=0o700)
    for part in ['data/frames', 'data/runtime', 'models', 'config']:
        (destination / part).mkdir(parents=True, exist_ok=True, mode=0o700)
    database = destination / 'data' / 'ulytau.db'
    shutil.copyfile(backup / 'ulytau.db', database)
    os.chmod(database, 0o600)
    path_map = {}
    with closing(sqlite3.connect(database)) as conn:
        for original_ref, source, relative in verified:
            target = destination / 'data' / 'frames' / relative
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            shutil.copyfile(source, target)
            os.chmod(target, 0o600)
            new_ref = str(PurePosixPath(stored_frames_root) / relative) if stored_frames_root else str(target)
            if original_ref in path_map and path_map[original_ref] != new_ref:
                raise ValueError('Ambiguous evidence reference in backup')
            path_map[original_ref] = new_ref
            for table, columns in [('violations', ['shot_detect', 'shot_fix']),
                                   ('zone_visits', ['shot_in', 'shot_out']),
                                   ('parkings', ['shot_in', 'shot_out']),
                                   ('notification_jobs', ['image_path'])]:
                if conn.execute('SELECT 1 FROM sqlite_master WHERE type=? AND name=?', ('table', table)).fetchone():
                    available = {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}
                    for column in columns:
                        if column not in available:
                            continue
                        conn.execute(f'UPDATE {table} SET {column}=? WHERE {column}=?',
                                     (new_ref, original_ref))
        from backend.app.cases import rebind_after_restore
        reviews = rebind_after_restore(conn, path_map, frames_root=destination / 'data' / 'frames',
                                       stored_frames_root=stored_frames_root)
        if conn.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise ValueError('Restored database failed its integrity check')
        conn.commit()
    if configuration_bytes is not None:
        target = destination / 'config' / 'settings.json'
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(configuration_bytes)
            stream.flush()
            os.fsync(stream.fileno())
    return {'restored': True, 'evidence_files': len(verified), 'credentials_restored': accounts_restored,
            'environment_credentials_restored': False, 'account_hashes_restored': accounts_restored,
            'account_sessions_revoked': sessions_revoked, 'private_configuration_restored': configuration_bytes is not None,
            'models_restored': False, 'notifications_started': False, 'reviews': reviews}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--backup', type=Path, required=True)
    ap.add_argument('--destination', type=Path, required=True)
    ap.add_argument('--stored-frames-root', help='Optional container path, e.g. /app/data/frames')
    args = ap.parse_args()
    try:
        result = restore_backup(args.backup, args.destination, stored_frames_root=args.stored_frames_root)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        print(f'Restore did not complete: {type(exc).__name__}', file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps(result))


if __name__ == '__main__':
    main()
