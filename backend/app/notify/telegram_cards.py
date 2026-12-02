"""Store the exact PDF the operator reviewed before enqueueing it."""
import hashlib
import json
import secrets
import time

from fastapi import HTTPException

from .. import config, db
from . import settings

SOURCE = "telegram_card_drafts"
TOPIC = "violations"
DRAFT_SECONDS = 600
MAX_BYTES = 8 * 1024 * 1024


def fingerprint(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def routes(cfg=None):
    if cfg is None:
        cfg = settings.read_raw_notifications(refresh=True)
    token = settings.credentials("telegram", cfg)["token"]
    if not cfg.get("telegram_enabled") or not token or any(char in token for char in "/?# \r\n\t"):
        return "", {}
    # Explicit document shares use saved active contacts. Their subscriptions
    # control automated alerts and are never changed by a manual share.
    return fingerprint(token), settings.test_routes({**cfg, "telegram_bot_token": token}, "telegram")


def authorized(cfg, job):
    _, allowed = routes(cfg)
    recipient = allowed.get(job["recipient_key"])
    return bool(recipient and recipient["target"] == job["recipient_target"])


def recipients():
    _, allowed = routes()
    return [{"id": route["key"], "label": route["label"]} for route in allowed.values()]


def prepare(actor, vid, recipient_id, pdf, *, report_kind="", manifest=None):
    if len(pdf) > MAX_BYTES:
        raise HTTPException(413, "PDF карточки слишком большой для отправки")
    bot, allowed = routes()
    recipient = allowed.get(recipient_id)
    if recipient is None:
        raise HTTPException(409, "Получатель Telegram больше недоступен. Обновите список.")
    now = time.time()
    reference = secrets.token_urlsafe(24)
    if manifest is not None:
        manifest = {**manifest, "sha256": hashlib.sha256(pdf).hexdigest()}
    with db.conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("DELETE FROM telegram_card_drafts WHERE expires_t<=? AND job_id IS NULL", (now,))
        count = connection.execute("SELECT COUNT(*) FROM telegram_card_drafts WHERE actor=? AND job_id IS NULL", (actor,)).fetchone()[0]
        if count >= 5:
            raise HTTPException(429, "Закройте один из подготовленных документов или дождитесь окончания срока просмотра")
        connection.execute(
            "INSERT INTO telegram_card_drafts(reference,actor,violation_id,recipient_key,recipient_target,"
            "recipient_label,bot_fingerprint,pdf,expires_t,report_kind,manifest_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (reference, actor, vid, recipient_id, recipient["target"], recipient["label"], bot, pdf,
             now + DRAFT_SECONDS, report_kind, json.dumps(manifest, ensure_ascii=False) if manifest else ""))
    return {"reference": reference, "recipient_label": recipient["label"], "filename": filename(vid, report_kind),
            **({"manifest": manifest} if manifest else {})}


def authorized_document(entry):
    if not entry["manifest_json"]:
        return True  # Existing single cards and reports created before manifests.
    manifest = json.loads(entry["manifest_json"])
    allowed = {camera["id"] for camera in config.public_settings().get("cameras", [])}
    return (all(camera["id"] in allowed for camera in manifest["cameras"])
            and hashlib.sha256(entry["pdf"]).hexdigest() == manifest["sha256"])


def filename(vid, report_kind):
    return {"incidents": "camera-incidents.pdf", "violations": "violations.pdf"}.get(report_kind, f"violation-{vid}.pdf")


def get_draft(connection, actor, reference, *, document=False):
    fields = "id,violation_id,recipient_key,recipient_target,recipient_label,bot_fingerprint,expires_t,viewed_t,job_id,report_kind,manifest_json"
    if document:
        fields += ",pdf"
    entry = connection.execute(f"SELECT {fields} FROM telegram_card_drafts WHERE reference=? AND actor=?",
                               (reference, actor)).fetchone()
    if entry is None:
        raise HTTPException(404, "Черновик отправки не найден")
    if entry["job_id"] is None and entry["expires_t"] <= time.time():
        raise HTTPException(410, "Срок просмотра истёк. Подготовьте документ снова.")
    return entry


def preview(actor, reference):
    with db.conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        entry = get_draft(connection, actor, reference, document=True)
        if not authorized_document(entry):
            raise HTTPException(409, "Документ или доступ к камерам изменились. Подготовьте отчёт заново.")
        if entry["viewed_t"] is None:
            connection.execute("UPDATE telegram_card_drafts SET viewed_t=? WHERE id=?", (time.time(), entry["id"]))
    return filename(entry["violation_id"], entry["report_kind"]), entry["pdf"]


def discard(actor, reference):
    with db.conn() as connection:
        connection.execute("DELETE FROM telegram_card_drafts WHERE actor=? AND reference=? AND job_id IS NULL",
                           (actor, reference))


def status(actor, reference):
    connection = db.conn()
    entry = get_draft(connection, actor, reference)
    if entry["job_id"] is None:
        return {"status": "draft"}
    job = connection.execute("SELECT status FROM notification_jobs WHERE id=?", (entry["job_id"],)).fetchone()
    return {"status": job["status"] if job else "failed"}


def confirm(actor, username, reference):
    connection = db.conn()
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        entry = get_draft(connection, actor, reference, document=True)
        if entry["job_id"] is None:
            if entry["viewed_t"] is None:
                raise HTTPException(409, "Откройте PDF перед подтверждением отправки.")
            if not authorized_document(entry):
                raise HTTPException(409, "Документ или доступ к камерам изменились. Подготовьте отчёт заново.")
            bot, allowed = routes()
            recipient = allowed.get(entry["recipient_key"])
            if (not recipient or recipient["target"] != entry["recipient_target"]
                    or recipient["label"] != entry["recipient_label"] or bot != entry["bot_fingerprint"]):
                raise HTTPException(409, "Получатель или бот изменился. Подготовьте документ снова.")
            now = time.time()
            report_kind = entry["report_kind"]
            caption = ("Отчёт о сбоях камер" if report_kind == "incidents" else "Отчёт о нарушениях") if report_kind else f"Карточка №{entry['violation_id']}"
            job = connection.execute(
                "INSERT INTO notification_jobs(source_table,source_id,channel,topic,recipient_key,recipient_target,"
                "recipient_label,snapshot_version,text,next_attempt_t,created_t,updated_t)"
                " VALUES(?,?,'telegram',?,?,?,?,1,?,?,?,?)",
                (SOURCE, entry["id"], TOPIC, recipient["key"], recipient["target"], recipient["label"],
                 f"Yellow Line Guard · {caption}", now, now, now))
            connection.execute("UPDATE telegram_card_drafts SET job_id=? WHERE id=?", (job.lastrowid, entry["id"]))
            connection.execute("INSERT INTO audit_log(actor,action,source_table,source_id,note,created_t)"
                               " VALUES(?,?,?,?,?,?)",
                               (username, "telegram_pdf_confirmed", SOURCE if report_kind else "violations",
                                entry["id"] if report_kind else entry["violation_id"],
                                f"Telegram job #{job.lastrowid}", now))
    return status(actor, reference)


def document_for_job(job, token):
    rows = db.query("SELECT violation_id,pdf,bot_fingerprint,report_kind,manifest_json FROM telegram_card_drafts WHERE id=? AND job_id=?",
                    (job["source_id"], job["id"]))
    if not rows or rows[0]["bot_fingerprint"] != fingerprint(token) or not authorized_document(rows[0]):
        return None
    return filename(rows[0]["violation_id"], rows[0]["report_kind"]), rows[0]["pdf"]
