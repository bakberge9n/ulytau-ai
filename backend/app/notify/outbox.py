"""Durable delivery queue. Unknown delivery outcomes require explicit operator action."""
from datetime import datetime, timezone
import os
import time
from contextlib import nullcontext
from urllib.parse import urlsplit

from .. import config, db
from . import channels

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
    return f"{base}/#/{table}/{record_id}"


def enqueue(table: str, record_id: int, text: str | None = None, image_path: str = "", *, commit: bool = True) -> None:
    if table not in ("violations", "parkings"):
        raise ValueError("Unsupported event type")
    rows = db.query(f"SELECT * FROM {table} WHERE id=?", (record_id,))
    if not rows:
        raise ValueError("Event not found")
    row = rows[0]
    if row.get("status") not in ("fixed", "completed"):
        return
    if text is None:
        event_t = row.get("fixed_t") if table == "violations" else row.get("exit_t")
        stamp = datetime.fromtimestamp(event_t, timezone.utc).isoformat() if event_t is not None else "неизвестно"
        heading = "Нарушение жёлтой линии" if table == "violations" else "Завершение парковки"
        plate_label = "ГРНЗ" if row.get("plate_valid") else "Кандидат OCR (требует проверки)"
        text = (f"{heading} · №{record_id}\n{plate_label}: {row.get('plate') or 'номер не распознан'}\n"
                f"Камера: {row.get('camera_id', '')}\nВремя события UTC: {stamp}\n"
                f"{row.get('address') or row.get('zone') or ''}")
        if table == "parkings":
            text += f"\nНачислено: {row.get('amount') or 0} ₸"
        link = public_url(table, record_id)
        text += f"\nКарточка: {link}" if link else "\nПубличный адрес карточки не настроен."
        image_path = row.get("shot_fix" if table == "violations" else "shot_out") or ""
    now = time.time()
    cfg = config.get("notifications", {})
    c = db.conn()
    with c if commit else nullcontext():
        for channel in ("telegram", "email"):
            if cfg.get(channel + "_enabled"):
                c.execute("INSERT OR IGNORE INTO notification_jobs "
                    "(source_table,source_id,channel,text,image_path,next_attempt_t,created_t,updated_t) "
                    "VALUES(?,?,?,?,?,?,?,?)", (table, record_id, channel, text, image_path, now, now, now))


def summaries(table: str, record_id: int):
    return db.query("SELECT id,channel,status,attempts,last_error,created_t,updated_t,delivered_t "
                    "FROM notification_jobs WHERE source_table=? AND source_id=? ORDER BY id", (table, record_id))


def recover_interrupted(now=None):
    """Do not resend after a crash: a remote service may already have accepted it."""
    now = time.time() if now is None else now
    c = db.conn()
    with c:
        c.execute("UPDATE notification_jobs SET status='uncertain',last_error='delivery_interrupted',updated_t=? "
                  "WHERE status='sending' AND updated_t<?", (now, now - 120))


def process_due(now=None, limit=20):
    now = time.time() if now is None else now
    recover_interrupted(now)
    pending = db.query("SELECT * FROM notification_jobs WHERE status IN ('pending','retry') "
                       "AND next_attempt_t<=? ORDER BY id LIMIT ?", (now, limit))
    processed = 0
    for job in pending:
        if not config.get("notifications", {}).get(job["channel"] + "_enabled"):
            continue
        c = db.conn()
        with c:
            changed = c.execute("UPDATE notification_jobs SET status='sending',attempts=attempts+1,updated_t=? "
                                "WHERE id=? AND status IN ('pending','retry') AND next_attempt_t<=?", (now, job["id"], now)).rowcount
        if not changed:
            continue
        try:
            if job["channel"] == "telegram":
                result = channels.send_telegram(job["text"], job["image_path"] or None)
            elif job["channel"] == "email":
                result = channels.send_email("Yellow Line Guard: событие", job["text"], job["image_path"] or None)
            else:
                result = channels.DeliveryResult("failed", "unsupported_channel")
            # Backwards-compatible adapter for fakes/third-party channels.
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
        updated = time.time()
        with c:
            c.execute("UPDATE notification_jobs SET status=?,last_error=?,updated_t=?,delivered_t=?,next_attempt_t=? WHERE id=?",
                      (state, result.code, updated, updated if state == "delivered" else None,
                       now + min(3600, 30 * 2 ** (attempt - 1)), job["id"]))
            if state == "delivered" and job["source_table"] == "parkings":
                c.execute("UPDATE parkings SET sent=1 WHERE id=?", (job["source_id"],))
        processed += 1
    return processed
