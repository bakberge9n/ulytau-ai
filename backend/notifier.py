"""Explicitly started delivery service; no model/video access."""
import argparse
import logging
import sqlite3
import time

from backend.app import auth
from backend.app.notify import outbox


def main(argv=None):
    # monitoring imports outbox; defer this import to avoid a module cycle.
    from backend.app.monitoring import service_heartbeat

    parser = argparse.ArgumentParser(description="Deliver configured persistent notification jobs")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    auth.validate_configuration()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    service_error = False

    def heartbeat():
        service_heartbeat("notifier")

    try:
        while True:
            try:
                heartbeat()
                count = outbox.process_due(heartbeat=heartbeat)
                service_error = False
                heartbeat()
                if count:
                    logging.info("Processed notification jobs: %s", count)
            except (ValueError, OSError, sqlite3.Error) as exc:
                service_error = True
                detail = "storage_error" if isinstance(exc, (OSError, sqlite3.Error)) else "configuration_error"
                try:
                    service_heartbeat("notifier", state="error", detail=detail)
                except (OSError, sqlite3.Error):
                    pass  # A failed storage device cannot store its own alarm.
                logging.error("Notification service unavailable: %s", detail)
                if args.once:
                    raise SystemExit(2) from None
            if args.once:
                return
            time.sleep(2)
    finally:
        if not service_error:
            try:
                service_heartbeat("notifier", state="stopped")
            except (OSError, sqlite3.Error):
                logging.error("Notification service status unavailable: storage_error")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
