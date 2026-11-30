"""Durable per-recipient delivery queue with immutable destination snapshots.

Provider acceptance is distinct from recipient delivery/read confirmation.
Unknown outcomes require an explicit administrator decision before retrying.
"""
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timezone
import json
import math
import os
import time
from urllib.parse import urlsplit

from .. import db
from . import channels, settings

MAX_ATTEMPTS = 5


def public_url(table, record_id):
    base = os.environ.get("ULYTAU_PUBLIC_URL", "").rstrip("/")
    try:
        parts = urlsplit(base)
        _ = parts.port
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or not parts.netloc or parts.username or parts.password or parts.query or parts.fragment:
        return ""
    path = "camera-incidents" if table == "camera_incidents" else table
    return f"{base}/#/{path}/{record_id}"


def _public(value, default="не указано"):
    if value is None:
        return default
    value = str(value).strip()
    if not value or value.startswith("ENV:"):
        return default
    return " ".join(value.split())


def _stamp(value):
    try:
        return datetime.fromtimestamp(float(value), timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return "время не установлено"


def _queue(table, record_id, topic, text, image_path, parameters, *, commit=True):
    # CV workers can live for days: destinations and revocations must take
    # effect without restarting unrelated camera observations.
    cfg = settings.read_raw_notifications(refresh=True)
    now = time.time()
    c = db.conn()
    with c if commit else nullcontext():
        # Serialize first-batch creation across workers. Once created, the
        # complete recipient membership belongs to this event, even if routing
        # is edited before an accidental second enqueue. Legacy rows also count.
        if not c.in_transaction:
            c.execute("BEGIN IMMEDIATE")
        created = c.execute("INSERT OR IGNORE INTO notification_batches "
                            "(source_table,source_id,topic,created_t) VALUES(?,?,?,?)",
                            (table, record_id, topic, now)).rowcount
        if not created:
            return
        if c.execute("SELECT 1 FROM notification_jobs WHERE source_table=? AND source_id=? "
                     "AND (topic=? OR topic='') LIMIT 1", (table, record_id, topic)).fetchone():
            return
        for channel in ("telegram", "gmail", "whatsapp", "email"):
            for recipient in settings.recipients_for(cfg, channel, topic):
                payload = {}
                if channel == "whatsapp":
                    template = settings.WhatsAppSettings.model_validate(cfg.get("whatsapp", {}))
                    payload = {**template.model_dump(), "parameters": parameters}
                c.execute("INSERT OR IGNORE INTO notification_jobs "
                    "(source_table,source_id,topic,channel,recipient_key,recipient_target,recipient_label,"
                    "payload_json,snapshot_version,text,image_path,next_attempt_t,created_t,updated_t) "
                    "VALUES(?,?,?,?,?,?,?,?,1,?,?,?,?,?)",
                    (table, record_id, topic, channel, recipient["key"], recipient["target"], recipient["label"],
                     json.dumps(payload, ensure_ascii=False), text, image_path, now, now, now))


def enqueue(table: str, record_id: int, text: str | None = None, image_path: str = "", *, commit: bool = True) -> None:
    if table not in ("violations", "parkings"):
        raise ValueError("Unsupported event type")
    rows = db.query(f"SELECT * FROM {table} WHERE id=?", (record_id,))
    if not rows:
        raise ValueError("Event not found")
    row = rows[0]
    if row.get("status") not in ("fixed", "completed"):
        return
    topic = "violations" if table == "violations" else "parking"
    event_t = row.get("fixed_t") if table == "violations" else row.get("exit_t")
    stamp = _stamp(event_t)
    heading = "Материалы жёлтой линии" if table == "violations" else "Завершение парковки"
    camera = _public(row.get("camera_id"))
    address = _public(row.get("address") or row.get("zone"))
    plate_label = "ГРНЗ" if row.get("plate_valid") else "Кандидат OCR (требует проверки)"
    details = f"{plate_label}: {_public(row.get('plate'), 'номер не распознан')}"
    if table == "parkings":
        details += f"; начислено: {row.get('amount') or 0} ₸"
    else:
        details += "; требуется проверка сотрудником"
    link = public_url(table, record_id)
    if text is None:
        text = (f"{heading} · №{record_id}\n{plate_label}: {_public(row.get('plate'), 'номер не распознан')}\n"
                f"Камера: {camera}\nАдрес / зона: {address}\nВремя события UTC: {stamp}")
        if table == "parkings":
            text += f"\nНачислено: {row.get('amount') or 0} ₸"
        else:
            text += "\nМатериалы требуют проверки сотрудником."
        text += f"\nКарточка: {link}" if link else "\nПубличный адрес карточки не настроен."
        image_path = row.get("shot_fix" if table == "violations" else "shot_out") or ""
    parameters = [heading, camera, address, stamp, details, link or "Адрес карточки не настроен"]
    _queue(table, record_id, topic, text, image_path, parameters, commit=commit)


_INCIDENT_REASONS = {
    "stream_interrupted": "Источник перестал отдавать кадры",
    "stale_frame": "Устаревшие кадры",
    "stale": "Нет свежего подтверждения работы обработчика",
    "heartbeat_stale": "Нет свежего подтверждения работы обработчика",
    "not_started": "Нет подтверждения запуска камеры",
    "worker_stopped": "Обработчик остановлен",
    "source_open_failed": "Источник не открылся",
    "model_error": "Ошибка запуска или обработки моделей",
    "processing_error": "Ошибка обработки кадров",
    "invalid_clock": "Недостоверное время источника",
    "worker_stale": "Обработчик перестал сообщать о работе",
    "worker_not_started": "Обработчик не запущен",
    "initialization_timeout": "Обработчик не завершил запуск вовремя",
    "source_unavailable": "Источник видео недоступен",
    "missing_cv": "Не установлены зависимости распознавания",
    "detector_unavailable": "Детектор не загрузился",
    "ocr_unavailable": "Распознавание номера недоступно",
    "processing_failed": "Ошибка обработки видео",
    "shutdown": "Обработчик остановлен",
    "unknown_status": "Состояние обработчика неизвестно",
    "config_changed": "Обработчик перечитывает настройки",
    "preview_only": "Работает только предпросмотр",
}


def enqueue_camera_incident(incident_id: int, *, recovered: bool = False, commit: bool = True) -> None:
    rows = db.query("SELECT * FROM camera_incidents WHERE id=?", (incident_id,))
    if not rows:
        raise ValueError("Camera incident not found")
    row = rows[0]
    if recovered and row.get("recovered_t") is None:
        raise ValueError("Recovery was not observed")
    if not recovered and row.get("recovered_t") is not None:
        # Do not create a previously absent outage notification after recovery.
        return
    camera, address = _public(row.get("camera_id")), _public(row.get("address"))
    topic = "camera_recovered" if recovered else "camera_offline"
    heading = "Наблюдение камеры восстановлено" if recovered else "Обнаружен сбой наблюдения камеры"
    stamp = _stamp(row.get("recovered_t") if recovered else row.get("started_t"))
    reason = _INCIDENT_REASONS.get(row.get("reason"), "Нет достоверного рабочего наблюдения")
    details = (f"Начало наблюдаемого сбоя UTC: {_stamp(row.get('started_t'))}" if recovered
               else reason + "; это время первого замеченного сбоя, а не доказанное время физического отключения")
    link = public_url("camera_incidents", incident_id)
    text = (f"{heading} · №{incident_id}\nКамера: {camera}\nАдрес: {address}\n"
            f"{'Восстановление подтверждено' if recovered else 'Первый сбой замечен'} UTC: {stamp}\n{details}")
    if not recovered:
        text += f"\nОповещение сформировано UTC: {_stamp(row.get('detected_t'))}"
    text += f"\nКарточка: {link}" if link else "\nПубличный адрес карточки не настроен."
    _queue("camera_incidents", incident_id, topic, text, "",
           [heading, camera, address, stamp, details, link or "Адрес карточки не настроен"], commit=commit)


def summaries(table: str, record_id: int):
    return db.query("SELECT id,channel,topic,recipient_label,status,attempts,last_error,created_t,updated_t,delivered_t "
                    "FROM notification_jobs WHERE source_table=? AND source_id=? ORDER BY id", (table, record_id))


def recover_interrupted(now=None):
    """Do not resend after a crash: a remote service may already have accepted it."""
    now = time.time() if now is None else now
    c = db.conn()
    with c:
        c.execute("UPDATE notification_jobs SET status='uncertain',last_error='delivery_interrupted',updated_t=? "
                  "WHERE status='sending' AND updated_t<?", (now, now - 120))


def _authorized(cfg, job):
    if job.get("snapshot_version") != 1:
        return "recipient_snapshot_missing"
    current = settings.recipients_for(cfg, job["channel"], job["topic"])
    return "" if any(item["key"] == job["recipient_key"] and item["target"] == job["recipient_target"]
                     for item in current) else "recipient_revoked"


def _deliver(job, *, telegram_credentials=None):
    image = job["image_path"] or None
    target = job["recipient_target"]
    if job["channel"] == "telegram":
        if telegram_credentials is not None:
            return channels.send_telegram(job["text"], image, target,
                                           credential_snapshot=telegram_credentials)
        return channels.send_telegram(job["text"], image, target)
    subject = "Yellow Line Guard: " + ("камера восстановлена" if job["topic"] == "camera_recovered"
                                      else "сбой камеры" if job["topic"] == "camera_offline" else "событие")
    if job["channel"] == "gmail":
        return channels.send_gmail(subject, job["text"], image, target)
    if job["channel"] == "email":
        return channels.send_email(subject, job["text"], image, target)
    if job["channel"] == "whatsapp":
        return channels.send_whatsapp(job["text"], image, target, json.loads(job["payload_json"]))
    return channels.DeliveryResult("failed", "unsupported_channel")


def process_due(now=None, limit=20, *, heartbeat=None):
    now = time.time() if now is None else now
    recover_interrupted(now)
    cfg = settings.read_raw_notifications(refresh=True)
    enabled = [channel for channel in ("telegram", "gmail", "whatsapp", "email")
               if cfg.get(channel + "_enabled")]
    if not enabled:
        return 0
    # Paused platforms keep their jobs, but must not block an active platform
    # merely by occupying the first LIMIT rows in the persistent queue.
    slots = ",".join("?" for _ in enabled)
    pending = db.query("SELECT * FROM notification_jobs WHERE status IN ('pending','retry') "
                       f"AND channel IN ({slots}) AND next_attempt_t<=? ORDER BY id LIMIT ?",
                       (*enabled, now, limit))
    processed = 0
    for job in pending:
        if heartbeat is not None:
            heartbeat()
        # Re-read for every recipient: revocation between two network calls must
        # apply to the next call. An already in-flight request cannot be recalled.
        telegram_credentials = None
        try:
            cfg = settings.read_raw_notifications(refresh=True)
            if not cfg.get(job["channel"] + "_enabled"):
                continue
            if job["channel"] == "telegram":
                token = settings.credentials("telegram", cfg)["token"]
                telegram_credentials = channels.TelegramCredentialSnapshot(token=token)
                cfg = deepcopy(cfg)
                # Authorize and send against one resolved sender credential.
                # None intentionally represents a captured missing token:
                # legacy_value treats an empty string as an ENV fallback.
                # This shadow configuration is never persisted or logged.
                cfg["telegram_bot_token"] = token if token else None
            blocked = _authorized(cfg, job)
        except (ValueError, TypeError, KeyError, OSError):
            blocked = "invalid_notification_configuration"
        c = db.conn()
        with c:
            changed = c.execute("UPDATE notification_jobs SET status='sending',attempts=attempts+1,updated_t=? "
                                "WHERE id=? AND status IN ('pending','retry') AND next_attempt_t<=?", (now, job["id"], now)).rowcount
        if not changed:
            continue
        try:
            result = (channels.DeliveryResult("failed", blocked) if blocked
                      else _deliver(job, telegram_credentials=telegram_credentials))
            # Preserve the public adapter contract used by existing integrations.
            if isinstance(result, bool):
                result = channels.DeliveryResult("delivered" if result else "failed", "" if result else "delivery_failed")
        except Exception:
            result = channels.DeliveryResult("uncertain", "unexpected_delivery_error")
        state = result.status
        if state not in ("delivered", "retry", "failed", "uncertain", "disabled"):
            state = "uncertain"
        attempt = job["attempts"] + 1
        if state == "disabled":
            state = "failed"
        if state == "retry" and attempt >= MAX_ATTEMPTS:
            state = "failed"
        delay = min(3600, 30 * 2 ** (attempt - 1))
        retry_after = getattr(result, "retry_after", None)
        if isinstance(retry_after, (int, float)) and math.isfinite(retry_after):
            delay = max(delay, min(86400, max(1, retry_after)))
        updated = time.time()
        with c:
            c.execute("UPDATE notification_jobs SET status=?,last_error=?,updated_t=?,delivered_t=?,next_attempt_t=? WHERE id=?",
                      (state, result.code, updated, updated if state == "delivered" else None,
                       now + delay, job["id"]))
            if state == "delivered" and job["source_table"] == "parkings":
                c.execute("UPDATE parkings SET sent=1 WHERE id=?", (job["source_id"],))
        processed += 1
    return processed
