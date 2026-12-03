"""Durable per-recipient delivery queue with immutable destination snapshots.

Provider acceptance is distinct from recipient delivery/read confirmation.
Unknown outcomes require an explicit administrator decision before retrying.
"""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address
import json
import math
import os
import time
from urllib.parse import urlsplit

from .. import db
from . import channels, settings, telegram_cards

MAX_ATTEMPTS = 5
KAZAKHSTAN_TIME = timezone(timedelta(hours=5))
TEST_SOURCE = "notification_tests"
TEST_INTERVAL = 60
TEST_EXPIRY = 120


def public_base_url(*, remote=False):
    base = os.environ.get("ULYTAU_PUBLIC_URL", "").strip().rstrip("/")
    if any(char.isspace() or ord(char) < 32 or char == "\\" for char in base):
        return ""
    try:
        parts = urlsplit(base)
        _ = parts.port
    except ValueError:
        return ""
    if (parts.scheme not in ("http", "https") or not parts.hostname or "@" in parts.netloc
            or "?" in base or "#" in base or "%" in parts.netloc):
        return ""
    if remote:
        host = parts.hostname.rstrip(".")
        if host == "localhost" or host.endswith(".localhost") or host.isdigit():
            return ""
        try:
            address = ip_address(host)
        except ValueError:
            # Browsers also accept shortened/octal hexadecimal IPv4 literals.
            if all(part.isdigit() or part.startswith("0x") for part in host.split(".")):
                return ""
        else:
            address = getattr(address, "ipv4_mapped", None) or address
            if address.is_loopback or address.is_unspecified:
                return ""
    return base


def public_url(table, record_id):
    base = public_base_url(remote=True)
    if not base:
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


def _incident_stamp(value):
    try:
        return datetime.fromtimestamp(value, KAZAKHSTAN_TIME).strftime("%d.%m.%Y в %H:%M:%S (UTC+5)")
    except (TypeError, ValueError, OverflowError, OSError):
        return "время не установлено"


def _incident_duration(start, end):
    minutes, seconds = divmod(max(0, int(end - start)), 60)
    hours, minutes = divmod(minutes, 60)
    return " ".join(part for part in (f"{hours} ч" if hours else "", f"{minutes} мин" if minutes else "", f"{seconds} с") if part)


def _queue(table, record_id, topic, text, image_path, parameters, *, commit=True,
           channels_to_send=("telegram", "gmail", "whatsapp", "email")):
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
        for channel in channels_to_send:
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
    "disabled": "Камера отключена в настройках",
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
    disabled = row.get("reason") == "disabled" and not recovered
    heading = ("🟢 Наблюдение камеры восстановлено" if recovered else
               "🔴 Камера отключена администратором" if disabled else "🔴 Обнаружен сбой наблюдения камеры")
    stamp = _incident_stamp(row["closed_t"] if recovered else row["started_t"])
    reason = _INCIDENT_REASONS.get(row.get("reason"), "Нет достоверного рабочего наблюдения")
    elapsed = _incident_duration(row["started_t"], row["recovered_t"] if recovered else row["detected_t"])
    details = (f"Начало наблюдаемого сбоя: {_incident_stamp(row['started_t'])} · "
               f"Первые признаки восстановления: {_incident_stamp(row['recovered_t'])} · Продолжительность сбоя: {elapsed}" if recovered
               else reason if disabled else
               f"{reason} · Зарегистрирован: {_incident_stamp(row['detected_t'])} · Наблюдался к регистрации: {elapsed}")
    link = public_url("camera_incidents", incident_id)
    text = (f"{heading} · №{incident_id}\nКамера: {camera}\nАдрес: {address}\n"
            f"{'Восстановление подтверждено' if recovered else 'Отключена' if disabled else 'Первый сбой замечен'}: {stamp}\n"
            + details.replace(" · ", "\n"))
    text += f"\nКарточка: {link}" if link else "\nПубличный адрес карточки не настроен."
    recipients = {"channels_to_send": ("telegram",)} if disabled else {}
    _queue("camera_incidents", incident_id, topic, text, "",
           [heading, camera, address, stamp, details, link or "Адрес карточки не настроен"], commit=commit, **recipients)


def summaries(table: str, record_id: int):
    sql = ("SELECT id,channel,topic,recipient_label,status,attempts,last_error,created_t,updated_t,delivered_t "
           "FROM notification_jobs WHERE (source_table=? AND source_id=?)")
    params = [table, record_id]
    if table == "violations":
        sql += " OR id IN (SELECT job_id FROM telegram_card_drafts WHERE violation_id=? AND job_id IS NOT NULL)"
        params.append(record_id)
    return db.query(sql + " ORDER BY id", params)


def latest_tests():
    rows = db.query("SELECT id,channel,recipient_label,status,last_error,created_t FROM notification_jobs "
                    "WHERE id IN (SELECT MAX(id) FROM notification_jobs WHERE source_table=? GROUP BY channel)",
                    (TEST_SOURCE,))
    for row in rows:
        if row["status"] == "pending" and time.time() >= row["created_t"] + TEST_EXPIRY:
            row.update(status="failed", last_error="test_expired")
    return {row["channel"]: row for row in rows}


def enqueue_test(cfg, channel, recipient, actor):
    now = time.time()
    heading = "ТЕСТ · Yellow Line Guard"
    stamp = _incident_stamp(now)
    details = "Проверка канала администратором. Инцидента нет."
    payload = {}
    if channel == "whatsapp":
        template = settings.WhatsAppSettings.model_validate(cfg.get("whatsapp", {}))
        payload = {**template.model_dump(), "parameters": [heading, "Тест", "—", stamp, details, "—"]}
    c = db.conn()
    with c:
        c.execute("BEGIN IMMEDIATE")
        previous = c.execute("SELECT created_t,status FROM notification_jobs WHERE source_table=? AND channel=? "
                             "ORDER BY id DESC LIMIT 1", (TEST_SOURCE, channel)).fetchone()
        if previous and (previous["created_t"] > now - TEST_INTERVAL or previous["status"] == "sending"
                         or (previous["status"] == "pending" and previous["created_t"] > now - TEST_EXPIRY)):
            return None
        audit = c.execute("INSERT INTO audit_log(actor,action,source_table,source_id,note,created_t) VALUES(?,?,?,?,?,?)",
                          (actor, "notification_test", TEST_SOURCE, 0, channel, now))
        job = c.execute("INSERT INTO notification_jobs "
                        "(source_table,source_id,topic,channel,recipient_key,recipient_target,recipient_label,"
                        "payload_json,snapshot_version,text,next_attempt_t,created_t,updated_t) "
                        "VALUES(?,?,?,?,?,?,?,?,1,?,?,?,?)",
                        (TEST_SOURCE, audit.lastrowid, recipient["topic"], channel, recipient["key"], recipient["target"],
                         recipient["label"], json.dumps(payload, ensure_ascii=False), f"{heading}\n{stamp}\n{details}", now, now, now))
        c.execute("UPDATE audit_log SET source_id=? WHERE id=?", (job.lastrowid, audit.lastrowid))
    return job.lastrowid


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
    if job["source_table"] == telegram_cards.SOURCE:
        return "" if telegram_cards.authorized(cfg, job) else "recipient_revoked"
    channel = job["channel"]
    if job["source_table"] == TEST_SOURCE:
        cfg = {**cfg, channel + "_enabled": True}
    current = settings.recipients_for(cfg, channel, job["topic"])
    return "" if any(item["key"] == job["recipient_key"] and item["target"] == job["recipient_target"]
                     for item in current) else "recipient_revoked"


def _deliver(job, *, telegram_credentials=None, test_credentials=None):
    image = job["image_path"] or None
    target = job["recipient_target"]
    if job["channel"] == "telegram":
        if job["source_table"] == telegram_cards.SOURCE:
            document = telegram_cards.document_for_job(job, telegram_credentials.token)
            if document is None:
                return channels.DeliveryResult("failed", "document_or_bot_changed")
            return channels.send_telegram(job["text"], target=target, credential_snapshot=telegram_credentials,
                                          document=document)
        if telegram_credentials is not None:
            return channels.send_telegram(job["text"], image, target,
                                           credential_snapshot=telegram_credentials)
        return channels.send_telegram(job["text"], image, target)
    subject = "Yellow Line Guard: " + ("камера восстановлена" if job["topic"] == "camera_recovered"
                                      else "сбой камеры" if job["topic"] == "camera_offline" else "событие")
    extra = {}
    if job["source_table"] == TEST_SOURCE:
        subject = "ТЕСТ · Yellow Line Guard"
        extra["test_credentials"] = test_credentials
    if job["channel"] == "gmail":
        return channels.send_gmail(subject, job["text"], image, target, **extra)
    if job["channel"] == "email":
        return channels.send_email(subject, job["text"], image, target)
    if job["channel"] == "whatsapp":
        return channels.send_whatsapp(job["text"], image, target, json.loads(job["payload_json"]), **extra)
    return channels.DeliveryResult("failed", "unsupported_channel")


def _deliver_test(job):
    if time.time() >= job["created_t"] + TEST_EXPIRY:
        return channels.DeliveryResult("failed", "test_expired")
    channel = job["channel"]
    try:
        cfg = settings.read_raw_notifications(refresh=True)
        credentials = settings.credentials(channel, cfg)
        snapshot = None
        if channel == "telegram":
            token = credentials["token"]
            snapshot = channels.TelegramCredentialSnapshot(token=token)
            cfg = {**cfg, "telegram_bot_token": token or None}
        blocked = _authorized(cfg, job)
        if blocked:
            return channels.DeliveryResult("failed", blocked)
        if channel == "whatsapp":
            current = settings.WhatsAppSettings.model_validate(cfg.get("whatsapp", {})).model_dump()
            queued = json.loads(job["payload_json"])
            if any(queued[key] != value for key, value in current.items()):
                return channels.DeliveryResult("failed", "test_template_changed")
    except (ValueError, TypeError, KeyError, OSError):
        return channels.DeliveryResult("failed", "invalid_notification_configuration")
    if time.time() >= job["created_t"] + TEST_EXPIRY:
        return channels.DeliveryResult("failed", "test_expired")
    return _deliver(job, telegram_credentials=snapshot, test_credentials=credentials)


def process_due(now=None, limit=20, *, heartbeat=None):
    now = time.time() if now is None else now
    recover_interrupted(now)
    cfg = settings.read_raw_notifications(refresh=True)
    enabled = [channel for channel in ("telegram", "gmail", "whatsapp", "email")
               if cfg.get(channel + "_enabled")]
    # Paused platforms keep their jobs, but must not block an active platform
    # merely by occupying the first LIMIT rows in the persistent queue.
    slots = ",".join("?" for _ in enabled) or "NULL"
    pending = db.query("SELECT * FROM notification_jobs WHERE status IN ('pending','retry') "
                       f"AND (source_table=? OR channel IN ({slots})) AND next_attempt_t<=? ORDER BY id LIMIT ?",
                       (TEST_SOURCE, *enabled, now, limit))
    processed = 0
    for job in pending:
        if heartbeat is not None:
            heartbeat()
        # Re-read for every recipient: revocation between two network calls must
        # apply to the next call. An already in-flight request cannot be recalled.
        telegram_credentials = None
        is_test = job["source_table"] == TEST_SOURCE
        blocked = ""
        if not is_test:
            try:
                cfg = settings.read_raw_notifications(refresh=True)
                if not cfg.get(job["channel"] + "_enabled"):
                    continue
                if job["channel"] == "telegram":
                    token = settings.credentials("telegram", cfg)["token"]
                    telegram_credentials = channels.TelegramCredentialSnapshot(token=token)
                    cfg = {**cfg, "telegram_bot_token": token or None}
                blocked = _authorized(cfg, job)
            except (ValueError, TypeError, KeyError, OSError):
                blocked = "invalid_notification_configuration"
        c = db.conn()
        with c:
            changed = c.execute("UPDATE notification_jobs SET status='sending',attempts=attempts+1,updated_t=? "
                                "WHERE id=? AND status IN ('pending','retry') AND next_attempt_t<=?",
                                (time.time() if is_test else now, job["id"], now)).rowcount
        if not changed:
            continue
        try:
            if is_test:
                result = _deliver_test(job)
            else:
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
        if state == "retry" and (is_test or attempt >= MAX_ATTEMPTS):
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
