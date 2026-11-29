"""Readiness checks without opening cameras, downloading weights or sending data."""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def inspect(*, camera_id: str | None = None, cv: bool = False) -> dict:
    from backend.app import auth, config, runtime
    checks = []

    def check(name, ok, detail):
        checks.append({'check': name, 'ok': bool(ok), 'detail': detail})

    check('python', (3, 12) <= sys.version_info[:2] < (3, 13),
          'Python 3.12 is the tested runtime')
    try:
        auth.validate_configuration()
        check('authentication', True, 'Authentication configuration is valid for selected mode')
    except ValueError:
        check('authentication', False, 'Invalid authentication settings; see docs/SECURITY.md')
    for module in ['fastapi', 'uvicorn', 'pydantic', 'numpy', 'PIL', 'simplejpeg', 'openpyxl', 'reportlab']:
        check('dependency:' + module, importlib.util.find_spec(module) is not None,
              'Installed module is required; this is not an import/inference benchmark')
    try:
        settings = config.load(force=True)
        check('configuration', bool(settings.get('cameras')), 'Configuration loaded with camera entries')
    except (OSError, ValueError, TypeError):
        check('configuration', False, 'Cannot read valid configuration')
    if camera_id:
        try:
            from backend.worker import resolve_camera, _is_live_source
            source, _, _ = resolve_camera(camera_id)
            check('camera_configuration', True, 'Configured camera, source, role and zone match')
            if not _is_live_source(source):
                check('source_file', Path(source).is_file(), 'Local source exists; content not processed')
        except (ValueError, OSError, TypeError):
            check('camera_configuration', False, 'Camera/source/zone configuration is incomplete')
    if cv:
        for module in ['cv2', 'ultralytics', 'fast_alpr', 'onnxruntime']:
            check('cv_dependency:' + module, importlib.util.find_spec(module) is not None,
                  'Package presence only; weights and inference remain separate checks')
    paths = {'database_directory': Path(os.environ.get('ULYTAU_DB', config.PROJECT_ROOT / 'data' / 'ulytau.db')).parent,
             'frames_directory': config.frames_path(), 'runtime_directory': runtime.runtime_path()}
    for name, path in paths.items():
        try:
            path.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryFile(dir=path) as f:
                f.write(b'preflight')
                f.flush()
            check(name, True, 'Writable directory')
        except OSError:
            check(name, False, 'Directory is not writable for this process')
    db_path = Path(os.environ.get('ULYTAU_DB', config.PROJECT_ROOT / 'data' / 'ulytau.db'))
    if db_path.is_file():
        try:
            with sqlite3.connect(db_path.resolve().as_uri() + '?mode=ro', uri=True) as conn:
                healthy = conn.execute('PRAGMA quick_check').fetchone()[0] == 'ok'
            check('sqlite', healthy, 'SQLite quick_check')
        except sqlite3.Error:
            check('sqlite', False, 'Cannot read/check existing SQLite database')
    else:
        check('sqlite', True, 'No database yet; API creates its schema on first start')
    try:
        free_mb = shutil.disk_usage(paths['database_directory']).free // (1024 * 1024)
        check('free_disk', free_mb >= 1024, f'{free_mb} MiB available; retention sizing is still required')
    except OSError:
        check('free_disk', False, 'Cannot inspect disk availability')
    return {'ok': all(item['ok'] for item in checks), 'checks': checks,
            'real_cv_verified': False, 'camera_connection_tested': False,
            'notifications_sent': False}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--camera')
    ap.add_argument('--cv', action='store_true')
    args = ap.parse_args()
    result = inspect(camera_id=args.camera, cv=args.cv)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(0 if result['ok'] else 2)


if __name__ == '__main__':
    main()
