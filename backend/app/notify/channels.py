from __future__ import annotations
import ssl, smtplib, urllib.request, urllib.parse, json, math, re
from urllib.error import HTTPError
from dataclasses import dataclass, field
from email.message import EmailMessage
from ..evidence import read_jpeg
from . import settings

@dataclass(frozen=True)
class DeliveryResult:
    status: str
    code: str = ""
    retry_after: float | None = None

    def __bool__(self):
        return self.status == "delivered"


def _retry_after(value):
    try:
        number = float(value)
        return min(86400, max(1, number)) if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _http_failure(exc: HTTPError, *, telegram=False) -> DeliveryResult:
    if exc.code == 429:
        delay = _retry_after(exc.headers.get("Retry-After")) if exc.headers else None
        if telegram:
            try:
                delay = _retry_after(json.loads(exc.read(1024 * 1024)).get("parameters", {}).get("retry_after")) or delay
            except (ValueError, OSError, AttributeError):
                pass
        return DeliveryResult("retry", "provider_rate_limit", delay)
    # A remote server may have accepted a POST before returning 5xx. Retrying
    # that unknown outcome could deliver a duplicate to the team.
    return DeliveryResult("failed" if 400 <= exc.code < 500 else "uncertain", "provider_http_error")


@dataclass(frozen=True)
class TelegramCredentialSnapshot:
    """Process-memory sender identity used by one authorized delivery attempt."""
    token: str = field(repr=False)
    enabled: bool = True


def send_telegram(text: str, image_path: str | None = None, target: str | None = None,
                  *, credential_snapshot: TelegramCredentialSnapshot | None = None,
                  document: tuple[str, bytes] | None = None) -> DeliveryResult:
    if credential_snapshot is None:
        # Existing three-positional-argument integrations keep their behavior.
        cfg = settings.read_raw_notifications(refresh=False)
        if not cfg.get("telegram_enabled"):
            return DeliveryResult("disabled", "channel_disabled")
        token = settings.credentials("telegram", cfg)["token"]
        chat_id = settings.legacy_value(cfg, "telegram_chat_id", "TELEGRAM_CHAT_ID") if target is None else target
    else:
        # The outbox already authorized this exact sender and explicit target.
        # Even an empty token is a captured value, never an ENV fallback signal.
        if not credential_snapshot.enabled:
            return DeliveryResult("disabled", "channel_disabled")
        token, chat_id = credential_snapshot.token, target
    if not token or not chat_id:
        return DeliveryResult("failed", "missing_credentials")
    if any(c in token for c in "/?# \r\n\t"):
        return DeliveryResult("failed", "invalid_credentials")
    try:
        settings.public_text(str(chat_id))
    except ValueError:
        return DeliveryResult("failed", "invalid_recipient")
    try:
        image = read_jpeg(image_path) if image_path else None
    except (OSError, ValueError):
        return DeliveryResult("failed", "invalid_evidence")
    attachment = None
    if document is not None:
        filename, content = document
        if (image is not None or not re.fullmatch(r"(?:violation-[1-9]\d{0,15}|violations|camera-incidents)\.pdf", filename)
                or not content.startswith(b"%PDF-")):
            return DeliveryResult("failed", "invalid_document")
        attachment = ("sendDocument", "document", filename, "application/pdf", content)
    elif image is not None:
        attachment = ("sendPhoto", "photo", "frame.jpg", "image/jpeg", image)
    if not text or len(text) > (1024 if attachment is not None else 4096):
        return DeliveryResult("failed", "telegram_text_too_long")
    try:
        if attachment is not None:
            method, field_name, filename, media_type, content = attachment
            url = f"https://api.telegram.org/bot{token}/{method}"
            import uuid
            boundary = uuid.uuid4().hex
            parts = []
            for k, v in {"chat_id": chat_id, "caption": text}.items():
                parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
            parts.append(
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field_name}\"; "
                f"filename=\"{filename}\"\r\nContent-Type: {media_type}\r\n\r\n".encode() + content + b"\r\n")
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
        if payload.get("error_code") == 429:
            return DeliveryResult("retry", "provider_rate_limit", _retry_after(payload.get("parameters", {}).get("retry_after")))
        return DeliveryResult("failed", "provider_rejected")
    except HTTPError as exc:
        return _http_failure(exc, telegram=True)
    except Exception:
        return DeliveryResult("uncertain", "delivery_outcome_unknown")

def _smtp_refusal(refused) -> DeliveryResult:
    codes = [int(item[0]) for item in refused.values()]
    return DeliveryResult("retry" if codes and all(400 <= code < 500 for code in codes) else "failed", "smtp_recipient_rejected")


def _send_smtp(subject, text, image, *, host, port, user, password, target, implicit_tls):
    phase = "prepare"
    try:
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = subject, user, target
        msg.set_content(text)
        if image is not None:
            msg.add_attachment(image, maintype="image", subtype="jpeg", filename="frame.jpg")
        ctx = ssl.create_default_context()
        phase = "connect"
        connection = (smtplib.SMTP_SSL(host, port, timeout=15, context=ctx) if implicit_tls
                      else smtplib.SMTP(host, port, timeout=15))
        with connection as session:
            if not implicit_tls:
                session.starttls(context=ctx)
            phase = "authenticate"
            session.login(user, password)
            phase = "send"
            refused = session.send_message(msg)
            acknowledgement = _smtp_refusal(refused) if refused else DeliveryResult("delivered")
            phase = "accepted"
        return acknowledgement
    except smtplib.SMTPAuthenticationError:
        return DeliveryResult("failed", "smtp_auth_failed")
    except smtplib.SMTPRecipientsRefused as exc:
        return _smtp_refusal(exc.recipients)
    except smtplib.SMTPResponseException as exc:
        if phase == "accepted":
            # SMTP accepted DATA; a QUIT failure does not undo that acceptance.
            return acknowledgement
        return DeliveryResult("retry" if 400 <= exc.smtp_code < 500 else "failed", "smtp_rejected")
    except Exception:
        if phase == "accepted":
            return acknowledgement
        if phase in ("connect", "authenticate"):
            return DeliveryResult("retry", "smtp_connection_failed")
        return DeliveryResult("failed", "invalid_email") if phase == "prepare" else DeliveryResult("uncertain", "delivery_outcome_unknown")


def send_email(subject: str, text: str, image_path: str | None = None, target: str | None = None) -> DeliveryResult:
    """Compatibility for existing explicitly configured generic SMTP installs."""
    cfg = settings.read_raw_notifications(refresh=False)
    if not cfg.get("email_enabled"):
        return DeliveryResult("disabled", "channel_disabled")
    raw = cfg.get("smtp", {})
    smtp = {key: settings.legacy_value(raw, key, "SMTP_" + key.upper()) for key in ("host", "user", "password", "to")}
    smtp["port"] = raw.get("port", 587)
    if target is not None:
        smtp["to"] = target
    try:
        image = read_jpeg(image_path) if image_path else None
    except (OSError, ValueError):
        return DeliveryResult("failed", "invalid_evidence")
    if not all(smtp.get(key) for key in ("host", "user", "password", "to")):
        return DeliveryResult("failed", "missing_credentials")
    try:
        smtp["to"] = settings.normalize_target("email", smtp["to"])
    except ValueError:
        return DeliveryResult("failed", "invalid_recipient")
    return _send_smtp(subject, text, image, host=smtp["host"], port=smtp["port"],
                      user=smtp["user"], password=smtp["password"], target=smtp["to"], implicit_tls=False)


def send_gmail(subject: str, text: str, image_path: str | None = None, target: str | None = None,
               *, test_credentials: dict | None = None) -> DeliveryResult:
    values = test_credentials
    if values is None:
        cfg = settings.read_raw_notifications(refresh=False)
        if not cfg.get("gmail_enabled"):
            return DeliveryResult("disabled", "channel_disabled")
        values = settings.credentials("gmail", cfg)
    if not values["user"] or not values["password"] or not target:
        return DeliveryResult("failed", "missing_credentials")
    try:
        sender = settings.normalize_target("gmail", values["user"])
        recipient = settings.normalize_target("gmail", target)
    except ValueError:
        return DeliveryResult("failed", "invalid_recipient")
    try:
        image = read_jpeg(image_path) if image_path else None
    except (OSError, ValueError):
        return DeliveryResult("failed", "invalid_evidence")
    return _send_smtp(subject, text, image, host="smtp.gmail.com", port=465,
                      user=sender, password=values["password"].replace(" ", ""),
                      target=recipient, implicit_tls=True)


def send_whatsapp(text: str, image_path: str | None = None, target: str | None = None,
                  payload: dict | None = None, *, test_credentials: dict | None = None) -> DeliveryResult:
    """Send a pre-approved six-parameter TEXT template, with a protected card URL.

    Evidence stays behind the authenticated application. This does not upload
    image bytes to Meta or automate a WhatsApp Web/browser session.
    """
    values = test_credentials
    if values is None:
        cfg = settings.read_raw_notifications(refresh=False)
        if not cfg.get("whatsapp_enabled"):
            return DeliveryResult("disabled", "channel_disabled")
        values = settings.credentials("whatsapp", cfg)
    complete, _ = settings.configured_credentials("whatsapp", {}, values=values)
    if not complete or not target:
        return DeliveryResult("failed", "missing_credentials")
    if any(ord(ch) < 33 or ord(ch) > 126 for ch in values["token"]):
        return DeliveryResult("failed", "invalid_credentials")
    try:
        target = settings.normalize_target("whatsapp", target)
    except ValueError:
        return DeliveryResult("failed", "invalid_recipient")
    try:
        if image_path:
            read_jpeg(image_path)
    except (OSError, ValueError):
        return DeliveryResult("failed", "invalid_evidence")
    try:
        template = settings.WhatsAppSettings.model_validate({
            "template_name": (payload or {}).get("template_name", ""),
            "language": (payload or {}).get("language", "")})
        params = (payload or {}).get("parameters")
        if (not template.template_name or not isinstance(params, list) or len(params) != 6
                or any(not isinstance(value, str) or not value or len(value) > 1024
                       or any(ord(ch) < 32 for ch in value) for value in params)):
            raise ValueError("Invalid template snapshot")
        body = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": target,
                "type": "template", "template": {"name": template.template_name,
                    "language": {"code": template.language}, "components": [
                        {"type": "body", "parameters": [{"type": "text", "text": value} for value in params]}]}}
        request = urllib.request.Request(
            f"https://graph.facebook.com/{values['api_version']}/{values['phone_number_id']}/messages",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": "Bearer " + values["token"], "Content-Type": "application/json"})
    except (TypeError, ValueError):
        return DeliveryResult("failed", "invalid_template_snapshot")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            result = json.loads(response.read(1024 * 1024))
        messages = result.get("messages", [])
        if messages and isinstance(messages[0].get("id"), str) and messages[0]["id"]:
            # Like SMTP/Telegram acceptance, this is not recipient read/delivery
            # confirmation. No delivery webhook is pretended here.
            return DeliveryResult("delivered")
        return DeliveryResult("uncertain", "provider_ack_missing")
    except HTTPError as exc:
        return _http_failure(exc)
    except Exception:
        return DeliveryResult("uncertain", "delivery_outcome_unknown")
