"""Explicitly started delivery service; no model/video access."""
import argparse
import logging
import time

from backend.app import auth, config
from backend.app.notify import outbox


def main():
    parser = argparse.ArgumentParser(description="Deliver configured persistent notification jobs")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    auth.validate_configuration()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    while True:
        config.load(force=True)
        count = outbox.process_due()
        if count:
            logging.info("Processed notification jobs: %s", count)
        if args.once:
            return
        time.sleep(2)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
