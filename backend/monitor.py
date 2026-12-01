"""Independent camera watchdog. Records/queues incidents; never sends messages."""
import argparse
import logging
import sqlite3
import time

from backend.app import auth, monitoring, runtime


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    auth.validate_configuration()
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    # One watchdog per instance; SQLite still protects against concurrent scans.
    with runtime.camera_lock('__camera_monitor__'):
        failed = False
        try:
            while True:
                try:
                    result = monitoring.scan()
                    if any(result.values()):
                        logging.info('Camera incident counts: opened=%d recovered=%d closed=%d',
                                     len(result['opened']), len(result['recovered']), len(result['closed_without_recovery']))
                    failed = False
                except (ValueError, OSError, sqlite3.Error, TypeError, KeyError) as exc:
                    failed = True
                    try:
                        monitoring.service_heartbeat('monitor', state='error', detail=(
                            'storage_error' if isinstance(exc, (OSError, sqlite3.Error)) else 'configuration_error'))
                    except (OSError, sqlite3.Error):
                        pass
                    logging.error('Camera monitoring configuration/storage is unavailable')
                    if args.once:
                        raise SystemExit(2)
                if args.once:
                    return
                time.sleep(monitoring.SCAN_INTERVAL_SEC)
        finally:
            if not failed:
                try:
                    monitoring.service_heartbeat('monitor', state='stopped')
                except (OSError, sqlite3.Error):
                    logging.error('Camera monitoring status storage is unavailable')


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        pass
