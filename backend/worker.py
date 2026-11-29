from __future__ import annotations

import argparse
import logging
import math
import time

from backend.app.pipeline.engine import VisionEngine
from backend.app.pipeline.zones import ZoneSet, Zone
from backend.app import config

logger = logging.getLogger(__name__)


def _positive_float(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _is_live_source(source: str) -> bool:
    return source.lower().startswith(
        ("rtsp://", "rtsps://", "http://", "https://", "rtmp://", "udp://", "tcp://")
    )


class FrameClock:
    """Translate media/monotonic time into Unix event timestamps.

    This helper performs no I/O. For files, epoch_anchor is the beginning
    of this processing run, not a claim about the recording's original date.
    The caller passes capture position and monotonic time explicitly so tests
    never need a real stream, models or a sleeping wall clock.
    """

    def __init__(self, *, live: bool, epoch_anchor: float,
                 monotonic_anchor: float = 0.0, fps: float | None = None,
                 accel: float = 1.0, simulate_time: bool = False):
        if not math.isfinite(epoch_anchor) or not math.isfinite(monotonic_anchor):
            raise ValueError("Clock anchors must be finite")
        acceleration = _positive_float(accel)
        if acceleration is None:
            raise ValueError("--accel must be a finite positive number")
        if acceleration != 1.0 and (live or not simulate_time):
            raise ValueError("--accel != 1 requires --simulate-time and a local video file")
        if live and simulate_time:
            raise ValueError("--simulate-time is only supported for local video files")
        self.live = live
        self.epoch_anchor = epoch_anchor
        self.monotonic_anchor = monotonic_anchor
        self.fps = _positive_float(fps)
        self.accel = acceleration
        self._last_elapsed: float | None = None

    def timestamp(self, *, frame_index: int = 0, position_msec: float | None = None,
                  monotonic_now: float | None = None) -> float:
        if self.live:
            if monotonic_now is None or not math.isfinite(monotonic_now):
                raise ValueError("A live source requires a finite monotonic timestamp")
            elapsed = monotonic_now - self.monotonic_anchor
            if elapsed < 0 or (self._last_elapsed is not None and elapsed < self._last_elapsed):
                raise ValueError("The live monotonic clock moved backwards")
        else:
            if frame_index < 0:
                raise ValueError("frame_index must be non-negative")
            try:
                position = float(position_msec) / 1000.0
            except (TypeError, ValueError):
                position = float("nan")
            position_valid = (
                math.isfinite(position) and position >= 0
                and (position > 0 or frame_index == 0)
                and (self._last_elapsed is None or position > self._last_elapsed)
            )
            if position_valid:
                elapsed = position
            elif self.fps is not None:
                elapsed = frame_index / self.fps
                if self._last_elapsed is not None and elapsed <= self._last_elapsed:
                    raise ValueError("Neither video position nor frame/FPS time advances reliably")
            else:
                raise ValueError("Video position is unavailable and the source has no valid FPS")
        self._last_elapsed = elapsed
        return self.epoch_anchor + elapsed * self.accel


def build_zoneset() -> ZoneSet:
    zs = [Zone(z["id"], z["name"], z["kind"], z["polygon"], z["camera_id"])
          for z in config.get("zones", [])]
    return ZoneSet(zones=zs)


def run(camera_id: str, source: str, role: str, accel: float = 1.0,
        simulate_time: bool = False):
    live = _is_live_source(source)
    # Validate before opening a stream or initializing any expensive models.
    FrameClock(live=live, epoch_anchor=0.0, accel=accel, simulate_time=simulate_time)
    try:
        import cv2
    except ImportError:
        logger.error("OpenCV не установлен — установите CV-зависимости")
        raise SystemExit(1)

    engine = VisionEngine(camera_id, role, build_zoneset())
    if not engine.detector.available:
        logger.error("[%s] Детектор ТС недоступен; обработка не запущена. Проверьте модели и CV-зависимости.", camera_id)
        raise SystemExit(3)
    if not engine.recognizer.available:
        logger.warning("[%s] OCR недоступен: события будут сохраняться с нераспознанным номером.", camera_id)

    cam_cfg = next((c for c in config.get("cameras", []) if c["id"] == camera_id), {})
    fps_process = _positive_float(cam_cfg.get("fps_process", 5))
    if fps_process is None:
        raise ValueError("fps_process must be a finite positive number")

    cap = cv2.VideoCapture(source)
    try:
        if not cap.isOpened():
            # Do not print a source URL: RTSP credentials may be embedded in it.
            logger.error("[%s] Не удалось открыть источник видео", camera_id)
            raise SystemExit(2)

        src_fps = _positive_float(cap.get(cv2.CAP_PROP_FPS))
        step = max(1, int(src_fps / fps_process)) if src_fps is not None else 1
        clock = FrameClock(
            live=live, epoch_anchor=time.time(), monotonic_anchor=time.monotonic(),
            fps=src_fps, accel=accel, simulate_time=simulate_time,
        )
        if not live:
            logger.info(
                "[%s] Время файла берётся из видеозаписи; календарная дата привязана к началу "
                "этого прогона, исходная дата съёмки неизвестна.", camera_id,
            )
        if accel != 1.0:
            logger.warning("[%s] СИМУЛЯЦИЯ ВРЕМЕНИ: временная шкала файла умножается на %sx.", camera_id, accel)
        if src_fps is None:
            logger.warning("[%s] FPS источника неизвестен; каждый кадр будет обработан без пропуска.", camera_id)
        logger.info("[%s] role=%s source_fps=%s process=%s fps detector=ON alpr=%s",
                    camera_id, role, src_fps, fps_process,
                    "ON" if engine.recognizer.available else "OFF")

        idx = 0
        while True:
            ok, frame = cap.read()
            if not ok:
                if live:
                    logger.warning("[%s] Видеопоток прерван; worker остановлен, новые события не формируются.", camera_id)
                break
            idx += 1
            if idx % step:
                continue
            try:
                event_t = clock.timestamp(
                    frame_index=idx - 1,
                    position_msec=None if live else cap.get(cv2.CAP_PROP_POS_MSEC),
                    monotonic_now=time.monotonic() if live else None,
                )
            except ValueError as exc:
                logger.error("[%s] Недостоверная временная шкала источника: %s", camera_id, exc)
                raise SystemExit(4) from exc
            for event in engine.process(frame, t=event_t):
                print(f"[{camera_id}] {event}")
    finally:
        cap.release()
    logger.info("[%s] Обработка завершена. Кадров: %s, наблюдений ТС: %s, чтений номера: %s",
                camera_id, engine.stats.frames, engine.stats.vehicles_seen, engine.stats.plates_read)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--camera", required=True)
    ap.add_argument("--source", required=True, help="RTSP URL или путь к видеофайлу")
    ap.add_argument("--role", choices=["yellow_line", "parking"], required=True)
    ap.add_argument("--accel", type=float, default=1.0,
                    help="Множитель времени файла; кроме 1 требует --simulate-time")
    ap.add_argument("--simulate-time", action="store_true",
                    help="Явно включить симуляцию времени для локального видеофайла")
    a = ap.parse_args()
    try:
        run(a.camera, a.source, a.role, a.accel, a.simulate_time)
    except ValueError as exc:
        ap.error(str(exc))
