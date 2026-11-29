from __future__ import annotations
import os, ssl, smtplib, urllib.request, urllib.parse, json
from email.message import EmailMessage
from .. import config

def send_telegram(text: str, image_path: str | None = None) -> bool:
    cfg = config.get("notifications", {})
    if not cfg.get("telegram_enabled"):
        return False
    token = cfg.get("telegram_bot_token") or os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = cfg.get("telegram_chat_id") or os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        return False
    try:
        if image_path and os.path.exists(image_path):
            url = f"https://api.telegram.org/bot{token}/sendPhoto"
            import mimetypes, uuid
            boundary = uuid.uuid4().hex
            with open(image_path, "rb") as f:
                img = f.read()
            parts = []
            for k, v in {"chat_id": chat_id, "caption": text}.items():
                parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
            parts.append(
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; "
                f"filename=\"frame.jpg\"\r\nContent-Type: image/jpeg\r\n\r\n".encode() + img + b"\r\n")
            parts.append(f"--{boundary}--\r\n".encode())
            body = b"".join(parts)
            req = urllib.request.Request(url, data=body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        else:
            url = f"https://api.telegram.org/bot{token}/sendMessage"
            data = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode()
            req = urllib.request.Request(url, data=data)
        urllib.request.urlopen(req, timeout=10)
        return True
    except Exception:
        return False

def send_email(subject: str, text: str, image_path: str | None = None) -> bool:
    cfg = config.get("notifications", {})
    if not cfg.get("email_enabled"):
        return False
    smtp = cfg.get("smtp", {})
    try:
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = subject, smtp.get("user"), smtp.get("to")
        msg.set_content(text)
        if image_path and os.path.exists(image_path):
            with open(image_path, "rb") as f:
                msg.add_attachment(f.read(), maintype="image", subtype="jpeg", filename="frame.jpg")
        ctx = ssl.create_default_context()
        with smtplib.SMTP(smtp["host"], smtp.get("port", 587)) as s:
            s.starttls(context=ctx)
            s.login(smtp["user"], smtp.get("password", ""))
            s.send_message(msg)
        return True
    except Exception:
        return False
