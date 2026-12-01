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
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def inspect(*, camera_id: str | None = None, cv: bool = False, require_live: bool = False,
            preview_only: bool = False, require_public_url: bool = False,
            require_violation_notifications: bool = False, require_phone_cameras: bool = False) -> dict:
    from backend.app import auth, config, monitoring, runtime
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
        settings, raw = config.load_snapshot()
        check('configuration', bool(settings.get('cameras')), 'Configuration loaded with camera entries')
        from backend.app.main import SettingsPatch
        SettingsPatch.model_validate(config.public_settings(raw=raw))
        monitoring.settings(raw)
        camera_ids = {camera['id'] for camera in raw.get('cameras', [])}
        if any(zone.get('camera_id') not in camera_ids for zone in raw.get('zones', [])):
            raise ValueError('Zone camera mismatch')
        check('camera_and_monitoring_settings', True, 'Camera metadata, zones and monitoring intervals are valid')
    except (OSError, ValueError, TypeError):
        check('configuration', False, 'Cannot read valid configuration')
    violation_route = False
    try:
        from backend.app.notify import settings as routes
        raw_notifications = routes.read_raw_notifications()
        exported = routes.export_admin_settings(raw_notifications)
        check('notification_routes', True, 'Recipient formats and topics are valid; no message sent')
        for channel in routes.CHANNELS:
            if not raw_notifications.get(channel + '_enabled'):
                continue
            ready = exported['readiness'][channel]['configuration_complete']
            if channel == 'telegram' and channel not in raw_notifications.get('recipients', {}):
                target = routes.legacy_value(raw_notifications, 'telegram_chat_id', 'TELEGRAM_CHAT_ID')
                routes.normalize_target('telegram', target)
                ready = routes.configured_credentials(channel, raw_notifications)[0]
            check('notification:' + channel, ready,
                  'Local credentials/routing presence only; provider acceptance and delivery are unverified')
            if require_violation_notifications and ready and any(
                recipient['target'] for recipient in routes.recipients_for(raw_notifications, channel, 'violations')
            ):
                violation_route = True
    except (OSError, ValueError, TypeError):
        check('notification_routes', False, 'Invalid recipients or notification configuration')
    if require_violation_notifications:
        check('violation_notifications', violation_route,
              'At least one enabled and configured channel needs an active recipient for violations')
    if require_public_url:
        from backend.app.notify.outbox import public_base_url

        origin = urlsplit(public_base_url(remote=True))
        check('operator_url', origin.scheme == 'https' and not origin.path,
              'Set ULYTAU_PUBLIC_URL to the operator-facing HTTPS origin. Verify reachability on the phone separately.')
    if require_phone_cameras:
        from backend.app import phone_media

        try:
            phone = phone_media.settings()
        except phone_media.MediaError:
            check('phone_configuration', False, 'Invalid phone HTTPS origin or loopback media ports')
        else:
            check('phone_configuration', phone is not None, 'Phone publishing is enabled with a valid HTTPS origin and media ports'
                  if phone is not None else 'Set ULYTAU_PHONE_ENABLED=1 to enable phone publishing')
            if phone is not None:
                try:
                    cameras = phone_media.phone_cameras()
                    mismatches = sum(
                        camera.get('stream_url') != phone.rtsp_source(cid)
                        for cid, camera in cameras.items()
                    )
                    check('phone_camera_sources', mismatches == 0,
                          f'{len(cameras)} phone sources checked, {mismatches} differ from the configured RTSP endpoint')
                except (OSError, ValueError, TypeError, KeyError, AttributeError):
                    check('phone_camera_sources', False, 'Cannot verify the registered phone sources')
    if camera_id:
        try:
            from backend.worker import resolve_camera, _is_live_source
            source, _, _ = resolve_camera(camera_id, require_live=require_live, preview_only=preview_only)
            detail = 'Configured camera and source are ready for preview' if preview_only else 'Configured camera, source, role and zone match'
            check('camera_configuration', True, detail)
            if not _is_live_source(source):
                check('source_file', Path(source).is_file(), 'Local source exists; content not processed')
        except (ValueError, OSError, TypeError):
            check('camera_configuration', False, 'Camera/source/zone configuration is incomplete')
    cv_modules = ['cv2', 'ultralytics', 'fast_alpr', 'onnxruntime'] if cv else ['cv2'] if preview_only else []
    for module in cv_modules:
        check('cv_dependency:' + module, importlib.util.find_spec(module) is not None,
              'Package presence only; camera, weights and inference remain separate checks')
    if cv and not preview_only:
        from backend.app.pipeline.alpr import PlateRecognizer, explicit_ocr_paths, local_plate_files
        from backend.app.pipeline.detector import vehicle_weights_path
        from backend.app.pipeline.model_cache import DEFAULT_OCR_MODEL, STOCK_PLATE_MODEL, production_mode
        from backend.app.pipeline.openvino_plate import OPENVINO_PLATE_BACKEND, configured_plate_backend

        try:
            if configured_plate_backend() == OPENVINO_PLATE_BACKEND:
                PlateRecognizer()
                vehicle_weights_path(require_local=True)
                check('plate_detector_configuration', True, 'Pinned model initialized on GPU with local OCR')
            elif production_mode():
                vehicle_weights_path(require_local=True)
                local_plate_files(STOCK_PLATE_MODEL, DEFAULT_OCR_MODEL, explicit_ocr_paths())
                check('plate_detector_configuration', True, 'Local vehicle, plate detector and OCR files verified')
        except OSError:
            check('plate_detector_configuration', False, 'Cannot read local detector or OCR files')
        except (RuntimeError, ValueError) as exc:
            check('plate_detector_configuration', False, str(exc))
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
    for name, directory, label in (
        ('free_disk', paths['database_directory'], 'SQLite'),
        ('free_disk:frames', paths['frames_directory'], 'Evidence frames'),
    ):
        try:
            free_mib = shutil.disk_usage(directory.resolve()).free // (1024 * 1024)
            check(name, free_mib >= 1024, f'{label}: {free_mib} MiB available, 1024 MiB required')
        except OSError:
            check(name, False, f'Cannot inspect disk availability for {label}')
    return {'ok': all(item['ok'] for item in checks), 'checks': checks,
            'real_cv_verified': False, 'camera_connection_tested': False,
            'notifications_sent': False}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--camera')
    ap.add_argument('--cv', action='store_true')
    ap.add_argument('--require-live-source', action='store_true')
    ap.add_argument('--preview-only', action='store_true')
    ap.add_argument('--require-public-url', action='store_true')
    ap.add_argument('--require-violation-notifications', action='store_true')
    ap.add_argument('--require-phone-cameras', action='store_true',
                    help='Check phone configuration and registered loopback RTSP sources without opening streams')
    args = ap.parse_args()
    if (args.require_live_source or args.preview_only) and not args.camera:
        ap.error('--require-live-source and --preview-only require --camera')
    result = inspect(camera_id=args.camera, cv=args.cv, require_live=args.require_live_source,
                     preview_only=args.preview_only, require_public_url=args.require_public_url,
                     require_violation_notifications=args.require_violation_notifications,
                     require_phone_cameras=args.require_phone_cameras)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(0 if result['ok'] else 2)


if __name__ == '__main__':
    main()
