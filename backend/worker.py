from __future__ import annotations

import argparse
import logging
import math
import os
import signal
import time
from urllib.parse import urlsplit

from backend.app.pipeline.engine import VisionEngine
from backend.app.pipeline.zones import ZoneSet, Zone
from backend.app import auth, config, runtime
from backend.app.geometry import validate_polygon
from backend.app.live_capture import LatestFrameCapture, LiveCaptureError

logger = logging.getLogger(__name__)
LIVE_CAPTURE_IO_TIMEOUT_SEC = 10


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
    zs = [Zone(z["id"], z["name"], z["kind"], z["polygon"], z["camera_id"],
               threshold_n_sec=z.get("threshold_n_sec"))
          for z in config.get("zones", [])]
    return ZoneSet(zones=zs)


def resolve_camera(camera_id: str, source: str | None = None,
                   role: str | None = None, *, require_live: bool = False,
                   preview_only: bool = False, include_revision: bool = False):
    cfg, raw = config.load_snapshot()
    revision = runtime.camera_config_revision(camera_id, raw=raw)
    matching = [c for c in cfg.get("cameras", []) if c.get("id") == camera_id]
    if len(matching) != 1:
        raise ValueError("Укажите одну настроенную camera / камеру")
    camera = matching[0]
    if not camera.get('enabled', True) or camera.get('maintenance', False):
        raise ValueError("Камера отключена или переведена на обслуживание")
    chosen_role = role or camera.get("role")
    if chosen_role not in {"yellow_line", "parking"} or chosen_role != camera.get("role"):
        raise ValueError("Роль worker должна совпадать с ролью настроенной камеры")
    chosen_source = source if source is not None else camera.get("stream_url", "")
    if not isinstance(chosen_source, str) or not chosen_source.strip():
        raise ValueError("Источник камеры не настроен")
    live = _is_live_source(chosen_source)
    if require_live and not live:
        raise ValueError("Этот сервис предназначен только для live-потока")
    if live:
        try:
            parsed = urlsplit(chosen_source)
            placeholder = parsed.hostname in {None, "host", "HOST"} or parsed.username == "LOGIN"
        except ValueError:
            placeholder = True
        if placeholder:
            raise ValueError("Замените пример адреса камеры настоящим источником")
    elif "://" in chosen_source:
        raise ValueError("Неподдерживаемый тип источника камеры")
    fps_process = _positive_float(camera.get("fps_process", 5))
    if fps_process is None or fps_process > 120:
        raise ValueError("fps_process must be a finite positive number at most 120")
    kind = "forbidden" if chosen_role == "yellow_line" else "paid"
    if (os.environ.get("ULYTAU_ENV", "development").strip().lower() == "production"
            and cfg.get("parking", {}).get("accelerated_time_factor", 1) != 1):
        raise ValueError("Ускорение парковочного времени запрещено в рабочем режиме")
    if preview_only:
        # A real first frame is needed before any camera-specific polygon can
        # be drawn. Preview mode never constructs the event engine.
        result = (chosen_source, chosen_role, fps_process)
        return (*result, revision) if include_revision else result
    zones = [z for z in cfg.get("zones", []) if z.get("camera_id") == camera_id and z.get("kind") == kind]
    if not zones:
        raise ValueError("Для камеры нет настроенной зоны соответствующего типа")
    for zone in zones:
        polygon = zone.get("polygon", [])
        valid = isinstance(polygon, list) and len(polygon) >= 3
        valid = valid and all(isinstance(point, (list, tuple)) and len(point) == 2
                              and all(isinstance(v, (int, float)) and not isinstance(v, bool)
                                      and math.isfinite(v) and 0 <= v <= 1 for v in point)
                              for point in polygon)
        if not valid:
            raise ValueError("Некорректная геометрия зоны камеры")
        area = sum(polygon[i][0] * polygon[(i+1) % len(polygon)][1]
                   - polygon[(i+1) % len(polygon)][0] * polygon[i][1] for i in range(len(polygon)))
        if abs(area) < 1e-9:
            raise ValueError("Зона камеры имеет нулевую площадь")
        validate_polygon(polygon)
    result = (chosen_source, chosen_role, fps_process)
    return (*result, revision) if include_revision else result


def run(camera_id: str, source: str | None = None, role: str | None = None,
        accel: float = 1.0, simulate_time: bool = False, *, require_live: bool = False,
        preview_only: bool = False, preview_once: bool = False):
    preview_only = preview_only or preview_once
    if preview_only and (simulate_time or accel != 1.0):
        raise ValueError("Предпросмотр не использует симуляцию времени")
    configured_source = source is None
    source, role, fps_process, revision = resolve_camera(camera_id, source, role,
        require_live=require_live, preview_only=preview_only, include_revision=True)
    auth.validate_configuration()
    live = _is_live_source(source)
    FrameClock(live=live, epoch_anchor=0.0, accel=accel, simulate_time=simulate_time)
    with runtime.camera_lock(camera_id):
        _run_locked(camera_id, source, role, fps_process, live, accel, simulate_time,
                    preview_only=preview_only, preview_once=preview_once, started_revision=revision,
                    configured_source=configured_source)


def _run_locked(camera_id, source, role, fps_process, live, accel, simulate_time,
                *, preview_only=False, preview_once=False, started_revision=None, configured_source=True):
    engine = None
    cap = None
    live_capture = None
    current_packet = None
    clock = None
    max_frame_age = max(2.0, 3.0 / fps_process)
    state, reason = "error", "processing_failed"
    processed_frames = 0
    submitted_frames = analyzed_frames = analysis_errors = 0
    first_analysis = last_analysis = last_analyzed_at = analysis_seconds = None
    stream_observed_since = None
    previous_received = None
    started_revision = runtime.camera_config_revision(camera_id) if started_revision is None else started_revision
    status_revision = started_revision if configured_source else None
    phone_source = configured_source and live and not preview_only and any(
        camera['id'] == camera_id and camera.get('phone') is True
        for camera in config.raw_settings().get('cameras', []))
    runtime.write_status(camera_id, "initializing", camera_revision=status_revision)

    def capture_status():
        result = {'source_kind': 'live' if live else 'file'}
        diagnostics = {'submitted_frames': submitted_frames, 'analyzed_frames': analyzed_frames,
                       'analysis_errors': analysis_errors, 'last_analyzed_at': last_analyzed_at,
                       'analysis_seconds': analysis_seconds}
        if first_analysis is not None and last_analysis > first_analysis:
            diagnostics['analysis_fps'] = (analyzed_frames - 1) / (last_analysis - first_analysis)
        result['diagnostics'] = diagnostics
        if live:
            result['max_frame_age_seconds'] = max_frame_age
            result['stream_observed_since'] = stream_observed_since
            if live_capture is not None:
                metrics = live_capture.metrics()
                for name in ('received_frames', 'input_fps'):
                    diagnostics[name] = metrics.pop(name, None)
                result.update(metrics)
            if current_packet is not None and clock is not None:
                result['last_frame_received_at'] = (clock.epoch_anchor
                    + current_packet.received_monotonic - clock.monotonic_anchor)
                result['frame_age_seconds'] = max(0.0, time.monotonic() - current_packet.received_monotonic)
        return result

    try:
        if runtime.camera_config_revision(camera_id) != started_revision:
            state, reason = 'config_changed', 'config_changed'
            raise SystemExit(6)
        # Native FFmpeg errors can include source URLs. Our own errors use codes.
        os.environ.setdefault("OPENCV_FFMPEG_LOGLEVEL", "-8")
        os.environ.setdefault("OPENCV_LOG_LEVEL", "SILENT")
        try:
            import cv2
        except ImportError:
            reason = "missing_cv"
            logger.error("OpenCV не установлен — установите CV-зависимости")
            raise SystemExit(1)
        if not preview_only:
            with runtime.initializing_heartbeat(camera_id):
                engine = VisionEngine(camera_id, role, build_zoneset())
                if not engine.detector.available:
                    reason = "detector_unavailable"
                    logger.error("[%s] Детектор ТС недоступен; обработка не запущена. Проверьте модели и CV-зависимости.", camera_id)
                    raise SystemExit(3)
                if not engine.recognizer.available:
                    if os.environ.get("ULYTAU_ENV", "development").strip().lower() == "production":
                        reason = "ocr_unavailable"
                        logger.error("[%s] OCR-модель не готова; рабочий режим требует успешной загрузки моделей.", camera_id)
                        raise SystemExit(3)
                    logger.warning("[%s] OCR недоступен: события будут сохраняться с нераспознанным номером.", camera_id)
                if live:
                    # The first inference can outlast the freshness limit. Do
                    # it before taking any frame that could advance an episode.
                    engine.detector.warmup()
                if runtime.camera_config_revision(camera_id) != started_revision:
                    state, reason = 'config_changed', 'config_changed'
                    raise SystemExit(6)
        if live and all(hasattr(cv2, attr) for attr in (
                "CAP_FFMPEG", "CAP_PROP_OPEN_TIMEOUT_MSEC", "CAP_PROP_READ_TIMEOUT_MSEC")):
            capture_options = [
                cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, LIVE_CAPTURE_IO_TIMEOUT_SEC * 1000,
                cv2.CAP_PROP_READ_TIMEOUT_MSEC, LIVE_CAPTURE_IO_TIMEOUT_SEC * 1000,
            ]
            if hasattr(cv2, "CAP_PROP_N_THREADS"):
                # Leave CPU capacity for inference when several cameras decode in parallel.
                capture_options.extend((cv2.CAP_PROP_N_THREADS, 2))
            cap = cv2.VideoCapture(source, cv2.CAP_FFMPEG, capture_options)
        else:
            cap = cv2.VideoCapture(source)
        if not cap.isOpened():
            reason = "source_unavailable"
            logger.error("[%s] Не удалось открыть источник видео", camera_id)
            raise SystemExit(2)

        src_fps = _positive_float(cap.get(cv2.CAP_PROP_FPS))
        step = max(1, int(src_fps / fps_process)) if src_fps is not None else 1
        clock = FrameClock(live=live, epoch_anchor=time.time(), monotonic_anchor=time.monotonic(),
                           fps=src_fps, accel=accel, simulate_time=simulate_time)
        if not live:
            logger.info("[%s] Время файла берётся из записи; дата привязана к началу прогона, исходная дата съёмки неизвестна.", camera_id)
        if accel != 1.0:
            logger.warning("[%s] СИМУЛЯЦИЯ ВРЕМЕНИ: временная шкала файла умножается на %sx.", camera_id, accel)
        if src_fps is None:
            logger.warning("[%s] FPS источника неизвестен; кадры обрабатываются без пропуска.", camera_id)
        if preview_only:
            logger.info("[%s] Предпросмотр для настройки зон: модели и формирование событий отключены.", camera_id)
        else:
            logger.info("[%s] role=%s source_fps=%s process=%s fps detector=ON alpr=%s",
                        camera_id, role, src_fps, fps_process,
                        "ON" if engine.recognizer.available else "OFF")
        idx = 0
        last_sequence = 0
        next_sample = 0.0
        next_status = 0.0
        next_preview = 0.0
        if live:
            # Start after establishing the epoch/monotonic clock anchors. From
            # here the reader owns cap.read/release; inference cannot backlog a
            # Python frame queue. Local files keep their original PTS semantics.
            live_capture = LatestFrameCapture(cap).start()
        while True:
            # Small raw JSON file; checking before every read also catches rapid
            # file processing. A restart is safer than retaining old zone timers.
            if runtime.camera_config_revision(camera_id) != started_revision:
                state, reason = "config_changed", "config_changed"
                logger.warning("[%s] Настройки изменены; требуется новый запуск worker.", camera_id)
                raise SystemExit(6)
            if live:
                # RTSP may need an initial keyframe before it can decode. The
                # observation clock starts at the first fresh decoded frame.
                wait_timeout = max(max_frame_age, LIVE_CAPTURE_IO_TIMEOUT_SEC) if last_sequence == 0 else max_frame_age
                current_packet = live_capture.next_frame(
                    after_sequence=last_sequence, not_before=next_sample,
                    max_age=max_frame_age, timeout=wait_timeout)
                last_sequence = current_packet.sequence
                next_sample = current_packet.received_monotonic + 1.0 / fps_process
                frame = current_packet.frame
            else:
                ok, frame = cap.read()
                if not ok:
                    if processed_frames == 0:
                        reason = "source_unavailable"
                        logger.error("[%s] Источник не предоставил обрабатываемых кадров", camera_id)
                        raise SystemExit(2)
                    state, reason = "completed", "file_completed"
                    break
                idx += 1
                if (idx - 1) % step:
                    continue
            if not preview_only:
                try:
                    event_t = clock.timestamp(
                        frame_index=idx - 1,
                        position_msec=None if live else cap.get(cv2.CAP_PROP_POS_MSEC),
                        monotonic_now=current_packet.received_monotonic if live else None,
                    )
                except ValueError:
                    reason = "invalid_clock"
                    logger.error("[%s] Недостоверная временная шкала источника", camera_id)
                    raise SystemExit(4)
                def live_guard():
                    if runtime.camera_config_revision(camera_id) != started_revision:
                        raise LiveCaptureError('config_changed')
                    try:
                        live_capture.assert_fresh(current_packet, max_age=max_frame_age)
                    except LiveCaptureError as exc:
                        if exc.code == 'stale_frame':
                            raise LiveCaptureError('processing_stale_frame') from None
                        raise

                guard = live_guard if live else None
                kwargs = {'observation_guard': guard} if live else {}
                submitted_frames += 1
                started_analysis = time.monotonic()
                try:
                    for event in engine.process(frame, t=event_t, **kwargs):
                        # Plate text is personal data. Ordinary logs only carry event IDs.
                        logger.info("[%s] event=%s id=%s", camera_id, event.get("type"), event.get("id"))
                except Exception:
                    analysis_errors += 1
                    raise
                analyzed_frames += 1
                last_analysis = time.monotonic()
                if first_analysis is None:
                    first_analysis = last_analysis
                last_analyzed_at = time.time()
                analysis_seconds = last_analysis - started_analysis
            if live:
                received = current_packet.received_monotonic
                if previous_received is None or received - previous_received > max_frame_age:
                    stream_observed_since = clock.epoch_anchor + received - clock.monotonic_anchor
                previous_received = received
            processed_frames += 1
            now = time.monotonic()
            if now >= next_preview:
                if preview_only and runtime.camera_config_revision(camera_id) != started_revision:
                    state, reason = 'config_changed', 'config_changed'
                    raise SystemExit(6)
                saved = runtime.write_preview(camera_id, frame)
                if preview_only and not saved:
                    logger.error("[%s] Не удалось сохранить настоящий кадр предпросмотра", camera_id)
                    raise SystemExit(7)
                if phone_source:
                    try:
                        runtime.write_preview(camera_id, engine.draw_analysis(frame), annotated=True)
                    except Exception:
                        logger.warning("[%s] Не удалось наложить разметку на кадр анализа", camera_id)
                if preview_once:
                    state, reason = "completed", "preview_completed"
                    break
                next_preview = now + 2.0
            if now >= next_status:
                runtime.write_status(camera_id, "preview" if preview_only else "running",
                                     frames=processed_frames, detector_ready=not preview_only,
                                     ocr_ready=bool(engine and engine.recognizer.available),
                                     camera_revision=status_revision,
                                     **capture_status())
                next_status = now + runtime.WORKER_STATUS_INTERVAL_SEC
    except LiveCaptureError as exc:
        reason = exc.code
        if reason == 'config_changed':
            state = 'config_changed'
        logger.warning("[%s] Свежесть или непрерывность live-потока потеряна (%s); worker остановлен.",
                       camera_id, reason)
        raise SystemExit(6 if reason == 'config_changed' else 4 if reason == 'invalid_clock' else 5) from None
    except KeyboardInterrupt:
        state, reason = "stopped", "shutdown"
        raise SystemExit(130)
    except Exception as exc:
        # Never include exception text from codecs/model loaders; it can contain
        # a URL, filesystem path or source credentials.
        logger.error("[%s] Обработка остановлена (%s)", camera_id, type(exc).__name__)
        raise SystemExit(7) from None
    finally:
        try:
            if engine is not None:
                engine.invalidate(reason)
        finally:
            if live_capture is not None:
                if not live_capture.close():
                    # Some codecs may ignore their configured read timeout. Do
                    # not race release() against read(); process exit kills its
                    # daemon reader and the supervisor starts a fresh process.
                    logger.error("[%s] Чтение не завершилось в пределах тайм-аута; требуется завершение процесса.", camera_id)
            elif cap is not None:
                cap.release()
            runtime.write_status(
                camera_id, state, error_code=reason, camera_revision=status_revision,
                frames=processed_frames,
                detector_ready=bool(getattr(getattr(engine, "detector", None), "available", False)),
                ocr_ready=bool(getattr(getattr(engine, "recognizer", None), "available", False)),
                **capture_status(),
            )
    if preview_once:
        if state != "completed":
            raise SystemExit(5)
        logger.info("[%s] Один кадр предпросмотра сохранён. Модели и события не запускались.", camera_id)


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--camera", required=True)
    ap.add_argument("--source", help="Переопределение источника; обычно берётся из локальной конфигурации")
    ap.add_argument("--role", choices=["yellow_line", "parking"], help="По умолчанию из конфигурации камеры")
    ap.add_argument("--require-live-source", action="store_true", help="Запретить локальные файлы в сервисе с автоперезапуском")
    preview_modes = ap.add_mutually_exclusive_group()
    preview_modes.add_argument("--preview-only", action="store_true",
                    help="Только настоящий кадр для настройки зон; без моделей, событий и начислений")
    preview_modes.add_argument("--preview-once", action="store_true",
                               help="Сохранить один декодированный кадр и завершиться без моделей и событий")
    ap.add_argument("--accel", type=float, default=1.0,
                    help="Множитель времени файла; кроме 1 требует --simulate-time")
    ap.add_argument("--simulate-time", action="store_true",
                    help="Явно включить симуляцию времени для локального видеофайла")
    a = ap.parse_args()
    signal.signal(signal.SIGTERM, lambda signum, frame: (_ for _ in ()).throw(KeyboardInterrupt()))
    if hasattr(signal, 'SIGBREAK'):
        signal.signal(signal.SIGBREAK, lambda signum, frame: (_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        run(a.camera, a.source, a.role, a.accel, a.simulate_time,
            require_live=a.require_live_source, preview_only=a.preview_only, preview_once=a.preview_once)
    except (ValueError, RuntimeError) as exc:
        ap.error(str(exc))


if __name__ == "__main__":
    main()
