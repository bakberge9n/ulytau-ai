from __future__ import annotations
import os, ssl, smtplib, urllib.request, urllib.parse, json
from urllib.error import HTTPError
from dataclasses import dataclass
from email.message import EmailMessage
from .. import config
from ..evidence import read_jpeg

@dataclass(frozen=True)
class DeliveryResult:
    status: str
    code: str = ""

    def __bool__(self):
        return self.status == "delivered"


def send_telegram(text: str, image_path: str | None = None) -> DeliveryResult:
    cfg = config.get("notifications", {})
    if not cfg.get("telegram_enabled"):
        return DeliveryResult("disabled", "channel_disabled")
    token = cfg.get("telegram_bot_token") or os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = cfg.get("telegram_chat_id") or os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        return DeliveryResult("failed", "missing_credentials")
    try:
        image = read_jpeg(image_path) if image_path else None
    except (OSError, ValueError):
        return DeliveryResult("failed", "invalid_evidence")
    try:
        if image is not None:
            url = f"https://api.telegram.org/bot{token}/sendPhoto"
            import uuid
            boundary = uuid.uuid4().hex
            parts = []
            for k, v in {"chat_id": chat_id, "caption": text}.items():
                parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
            parts.append(
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; "
                f"filename=\"frame.jpg\"\r\nContent-Type: image/jpeg\r\n\r\n".encode() + image + b"\r\n")
            parts.append(f"--{boundary}--\r\n".encode())
            body = b"".join(parts)
            req = urllib.request.Request(url, data=body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        else:
            url = f"https://api.telegram.org/bot{token}/sendMessage"
            data = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode()
            req = urllib.request.Request(url, data=data)
        with urllib.request.urlopen(req, timeout=15) as response:
            payload = json.loads(response.read(1024 * 1024))
        if payload.get("ok") is True:
            return DeliveryResult("delivered")
        return DeliveryResult("retry" if payload.get("error_code") == 429 else "failed", "provider_rejected")
    except HTTPError as exc:
        if exc.code == 429:
            return DeliveryResult("retry", "provider_rate_limit")
        return DeliveryResult("failed" if 400 <= exc.code < 500 else "uncertain", "provider_http_error")
    except Exception:
        return DeliveryResult("uncertain", "delivery_outcome_unknown")

def send_email(subject: str, text: str, image_path: str | None = None) -> DeliveryResult:
    cfg = config.get("notifications", {})
    if not cfg.get("email_enabled"):
        return DeliveryResult("disabled", "channel_disabled")
    smtp = cfg.get("smtp", {})
    try:
        image = read_jpeg(image_path) if image_path else None
    except (OSError, ValueError):
        return DeliveryResult("failed", "invalid_evidence")
    if not all(smtp.get(key) for key in ("host", "user", "password", "to")):
        return DeliveryResult("failed", "missing_credentials")
    try:
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = subject, smtp.get("user"), smtp.get("to")
        msg.set_content(text)
        if image is not None:
            msg.add_attachment(image, maintype="image", subtype="jpeg", filename="frame.jpg")
        ctx = ssl.create_default_context()
        with smtplib.SMTP(smtp["host"], smtp.get("port", 587), timeout=15) as s:
            s.starttls(context=ctx)
            s.login(smtp["user"], smtp.get("password", ""))
            refused = s.send_message(msg)
        return DeliveryResult("uncertain", "some_recipients_rejected") if refused else DeliveryResult("delivered")
    except smtplib.SMTPResponseException as exc:
        return DeliveryResult("retry" if 400 <= exc.smtp_code < 500 else "failed", "smtp_rejected")
    except Exception:
        return DeliveryResult("uncertain", "delivery_outcome_unknown")
