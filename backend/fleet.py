"""Supervise independent live-camera workers on one explicitly sized host.

The supervisor never opens camera streams or loads CV models. Readiness of the
process supervisor is separate from each worker's real observation status.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import logging
import math
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time

from backend.app import auth, config, monitoring, phone_media, phone_pairing, runtime

logger = logging.getLogger(__name__)
PROJECT_ROOT = Path(__file__).resolve().parents[1]


class FleetConfigurationError(ValueError):
    """Public reason codes never interpolate config values or source URLs."""

    def __init__(self, code="configuration_error"):
        if code not in {"configuration_error", "capacity_exceeded", "storage_error"}:
            code = "configuration_error"
        self.code = code
        super().__init__(code)


@dataclass
class ManagedCamera:
    revision: str
    preview_only: bool = False
    process: object | None = None
    started_at: float = 0
    failures: int = 0
    next_start: float = 0


class FleetSupervisor:
    def __init__(self, *, cameras=None, phones=False, max_workers=4, poll_seconds=2.0,
                 restart_base=2.0, restart_max=60.0, stable_seconds=60.0,
                 shutdown_grace=10.0, kill_grace=5.0,
                 config_reader=None, spawn=None, clock=None, sleep=None, heartbeat=None):
        if type(max_workers) is not int or max_workers < 1:
            raise FleetConfigurationError()
        if (not isinstance(poll_seconds, (int, float)) or isinstance(poll_seconds, bool)
                or not math.isfinite(poll_seconds) or not 0.1 <= poll_seconds <= 10):
            raise FleetConfigurationError()
        for value in (restart_base, restart_max, stable_seconds, shutdown_grace, kill_grace):
            if (not isinstance(value, (int, float)) or isinstance(value, bool)
                    or not math.isfinite(value) or value <= 0):
                raise FleetConfigurationError()
        if restart_max < restart_base:
            raise FleetConfigurationError()
        selected = tuple(cameras) if cameras is not None else None
        if selected is not None and (not selected or len(set(selected)) != len(selected)
                                     or any(not self._valid_id(item) for item in selected)):
            raise FleetConfigurationError()
        self.selected = selected
        self.phones = phones
        self.max_workers, self.poll_seconds = max_workers, poll_seconds
        self.restart_base, self.restart_max = restart_base, restart_max
        self.stable_seconds, self.shutdown_grace, self.kill_grace = stable_seconds, shutdown_grace, kill_grace
        self.config_reader = config.raw_settings if config_reader is None else config_reader
        self.spawn = subprocess.Popen if spawn is None else spawn
        self.clock = time.monotonic if clock is None else clock
        self.sleep = time.sleep if sleep is None else sleep
        self.heartbeat = monitoring.service_heartbeat if heartbeat is None else heartbeat
        self.children: dict[str, ManagedCamera] = {}
        self.initialized = False
        self.state, self.detail = "running", ""
        self._last_heartbeat = float("-inf")

    @staticmethod
    def _valid_id(value):
        return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value))

    def _pulse(self, *, force=False, best_effort=False):
        now = self.clock()
        if force or now - self._last_heartbeat >= 2:
            try:
                self.heartbeat("fleet", state=self.state, detail=self.detail)
            except Exception:
                if not best_effort:
                    raise
                # A failed status store must never interrupt child termination.
                logger.error("Fleet status unavailable during cleanup: storage_error")
            finally:
                self._last_heartbeat = now

    def _desired(self):
        try:
            raw = self.config_reader()
            cameras = raw.get("cameras", [])
            if not isinstance(cameras, list):
                raise FleetConfigurationError()
            seen, desired = set(), {}
            paired_phones = None
            publishing = phone_media.publishing_camera_ids() if self.phones else None
            for camera in cameras:
                if not isinstance(camera, dict) or not self._valid_id(camera.get("id")):
                    raise FleetConfigurationError()
                identifier = camera["id"]
                if identifier in seen:
                    raise FleetConfigurationError()
                seen.add(identifier)
                if any(type(camera.get(key, default)) is not bool
                       for key, default in (("enabled", True), ("maintenance", False))):
                    raise FleetConfigurationError()
                if self.selected is not None and identifier not in self.selected:
                    continue
                if self.phones and camera.get("phone") is not True:
                    continue
                if camera.get("enabled", True) and not camera.get("maintenance", False):
                    preview_only = False
                    if camera.get("phone") is True:
                        if paired_phones is None:
                            paired_phones = phone_pairing.paired_camera_ids()
                        if identifier not in paired_phones:
                            continue
                        if self.phones and not self._phone_eligible(identifier, publishing):
                            continue
                        preview_only = not runtime.camera_has_analysis_zone(camera, raw)
                    desired[identifier] = runtime.camera_config_revision(identifier, raw=raw), preview_only
            if self.selected is not None and not set(self.selected).issubset(seen):
                raise FleetConfigurationError()
            if self.phones:
                # Keep assigned live workers. Extra phones wait for a free slot.
                ordered = dict.fromkeys([*self.children, *desired])
                admitted = [key for key in ordered if key in desired][:self.max_workers]
                return {key: desired[key] for key in admitted}
            return desired
        except FleetConfigurationError:
            raise
        except (ValueError, TypeError, KeyError, AttributeError):
            raise FleetConfigurationError() from None

    def _phone_eligible(self, identifier, publishing):
        entry = self.children.get(identifier)
        if entry and entry.process is not None and entry.process.poll() is None:
            return True  # Let the worker observe and record the interruption.
        if identifier not in publishing:
            return False
        try:
            with runtime.camera_lock(identifier):
                return True
        except RuntimeError:
            # Existing fleet workers keep their ownership. The worker also
            # takes the lock itself to handle a concurrent launch safely.
            return False

    def _backoff(self, identifier, entry, *, code):
        # A bounded exponent prevents a long-running offline camera accumulating
        # an enormous integer, while attempts continue at the maximum interval.
        entry.failures = min(32, entry.failures + 1)
        delay = min(self.restart_max, self.restart_base * 2 ** (entry.failures - 1))
        entry.next_start = self.clock() + delay
        logger.warning("Worker retry scheduled: camera=%s code=%s delay_seconds=%.1f", identifier, code, delay)

    def _launch(self, identifier, entry):
        environment = dict(os.environ)
        existing = environment.get("PYTHONPATH", "")
        environment["PYTHONPATH"] = str(PROJECT_ROOT) + (os.pathsep + existing if existing else "")
        # Source URLs and credentials stay in private configuration/environment,
        # never command arguments or log messages. '=' also supports a valid
        # configured camera ID beginning with '-'. No shell is used.
        command = [sys.executable, "-m", "backend.worker", "--camera=" + identifier, "--require-live-source"]
        if entry.preview_only:
            command.append("--preview-only")
        options = {"env": environment, "stdin": subprocess.DEVNULL}
        if os.name == "nt":
            options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            options["start_new_session"] = True
        try:
            entry.process = self.spawn(command, **options)
        except OSError:
            self._backoff(identifier, entry, code="worker_start_failed")
            return False
        entry.started_at = self.clock()
        logger.info("Worker started: camera=%s", identifier)
        self._pulse()
        return True

    @staticmethod
    def _request_stop(process):
        if os.name == "nt":
            # worker.main handles SIGBREAK as KeyboardInterrupt, letting its
            # evidence finalization/invalidations run before forceful fallback.
            process.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            process.terminate()

    def _wait_group(self, processes, seconds):
        deadline = self.clock() + seconds
        while any(process.poll() is None for process in processes):
            self._pulse(best_effort=True)
            remaining = deadline - self.clock()
            if remaining <= 0:
                break
            self.sleep(min(0.1, remaining))

    def _stop_ids(self, identifiers):
        selected = [(identifier, self.children[identifier]) for identifier in identifiers
                    if identifier in self.children]
        processes = [entry.process for _, entry in selected if entry.process is not None]
        for process in processes:
            if process.poll() is None:
                try:
                    self._request_stop(process)
                except (OSError, ProcessLookupError):
                    # It may have exited between poll and the signal. If it is
                    # still present, the bounded forceful phase below handles it.
                    pass
        self._wait_group(processes, self.shutdown_grace)
        for process in processes:
            if process.poll() is None:
                try:
                    process.kill()
                except (OSError, ProcessLookupError):
                    pass
        self._wait_group(processes, self.kill_grace)
        lingering = False
        for identifier, entry in selected:
            process = entry.process
            if process is not None:
                if process.poll() is None:
                    lingering = True
                    logger.error("Worker did not stop after forced shutdown: camera=%s", identifier)
                    continue  # Keep its tracked handle; never overwrite it.
                process.wait(timeout=0)
                entry.process = None
                logger.info("Worker stopped: camera=%s", identifier)
        if lingering:
            raise RuntimeError("worker_shutdown_failed")

    def step(self):
        """One non-sleeping reconciliation (except bounded child shutdown)."""
        desired = self._desired()
        over_capacity = len(desired) > self.max_workers
        if over_capacity and not self.initialized:
            raise FleetConfigurationError("capacity_exceeded")

        if over_capacity and self.detail != "capacity_exceeded":
            logger.error("Fleet capacity exceeded: enabled=%s limit=%s; new cameras are paused",
                         len(desired), self.max_workers)
        elif not over_capacity and self.detail == "capacity_exceeded":
            logger.info("Fleet capacity restored: enabled=%s limit=%s", len(desired), self.max_workers)
        self.state = "error" if over_capacity else "running"
        self.detail = "capacity_exceeded" if over_capacity else ""
        self._pulse(force=True)

        removed = [identifier for identifier in self.children if identifier not in desired]
        changed = [identifier for identifier, entry in self.children.items()
                   if identifier in desired and (entry.revision, entry.preview_only) != desired[identifier]]
        self._stop_ids([*removed, *changed])
        for identifier in removed:
            del self.children[identifier]
        for identifier in changed:
            entry = self.children[identifier]
            entry.revision, entry.preview_only = desired[identifier]
            entry.failures, entry.next_start = 0, 0

        # During a running capacity error, preserve/restart only the already
        # assigned slots. No arbitrary subset of newly configured cameras starts.
        if not over_capacity:
            for identifier, (revision, preview_only) in desired.items():
                self.children.setdefault(identifier, ManagedCamera(revision, preview_only))

        started = []
        for identifier, entry in self.children.items():
            if entry.process is not None:
                code = entry.process.poll()
                if code is None:
                    continue
                entry.process.wait(timeout=0)
                entry.process = None
                if self.clock() - entry.started_at >= self.stable_seconds:
                    entry.failures = 0
                self._backoff(identifier, entry, code=code)
            if entry.process is None and self.clock() >= entry.next_start:
                if self._launch(identifier, entry):
                    started.append(identifier)
        self.initialized = True
        self._pulse()
        return {"configured": len(desired), "started": started, "stopped": removed,
                "processes": sum(entry.process is not None for entry in self.children.values()),
                "capacity_exceeded": over_capacity}

    def close(self):
        self._stop_ids(list(self.children))
        self.children.clear()
        if self.state != "error":
            self.state, self.detail = "stopped", ""
        self._pulse(force=True, best_effort=True)

    def run(self, stop_event=None):
        stop_event = threading.Event() if stop_event is None else stop_event
        try:
            while not stop_event.is_set():
                self.step()
                stop_event.wait(self.poll_seconds)
        except Exception as exc:
            self.state = "error"
            self.detail = (exc.code if isinstance(exc, FleetConfigurationError)
                           else "storage_error" if isinstance(exc, (OSError, sqlite3.Error))
                           else "configuration_error")
            self._pulse(force=True, best_effort=True)
            raise FleetConfigurationError(self.detail) from None
        finally:
            self.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--camera", action="append", help="Selected configured camera ID; repeat for a subset")
    parser.add_argument("--isolated", action="store_true", help="Supervise one camera alongside the main fleet")
    parser.add_argument("--phones", action="store_true", help="Supervise publishing QR phone cameras alongside the main fleet")
    parser.add_argument("--max-workers", type=int, default=None, help="Explicit simultaneous worker limit (default 4)")
    parser.add_argument("--poll-seconds", type=float, default=2.0, help="Config/process polling interval, 0.1–10 seconds")
    args = parser.parse_args(argv)
    if args.isolated and (not args.camera or len(args.camera) != 1):
        parser.error("--isolated requires exactly one --camera")
    if args.phones and (args.isolated or args.camera):
        parser.error("--phones discovers cameras automatically")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        maximum = int(os.environ.get("ULYTAU_MAX_WORKERS", "4")) if args.max_workers is None else args.max_workers
        auth.validate_configuration()
        separate = args.isolated or args.phones
        supervisor = FleetSupervisor(cameras=args.camera, phones=args.phones, max_workers=maximum,
                                     poll_seconds=args.poll_seconds, restart_max=8.0 if separate else 60.0,
                                     heartbeat=(lambda *_args, **_kwargs: None) if separate else None)
    except (ValueError, TypeError):
        logger.error("Fleet startup rejected: configuration_error")
        raise SystemExit(2) from None

    stop_event = threading.Event()
    old_handlers = {}
    # Set an event rather than interrupting Popen between child creation and
    # handle assignment. A second stop signal also leaves cleanup uninterrupted.
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            number = getattr(signal, name)
            old_handlers[number] = signal.getsignal(number)
            signal.signal(number, lambda signum, frame: stop_event.set())
    locked = False
    try:
        lock_key = "__isolated_fleet__:" + args.camera[0] if args.isolated else "__fleet_supervisor__"
        if args.phones:
            lock_key = "__phone_fleet_supervisor__"
        with runtime.camera_lock(lock_key):
            locked = True
            supervisor.run(stop_event)
    except (FleetConfigurationError, OSError, sqlite3.Error, RuntimeError) as exc:
        code = exc.code if isinstance(exc, FleetConfigurationError) else "service_unavailable"
        logger.error("Fleet stopped: %s", code if locked else "already_running_or_lock_unavailable")
        raise SystemExit(2) from None
    finally:
        for number, handler in old_handlers.items():
            signal.signal(number, handler)


if __name__ == "__main__":
    main()
