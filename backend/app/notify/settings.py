"""Public notification routing; credentials never enter the editable schema.

Routing reads RAW configuration so an accidentally placed ENV: reference cannot
turn a public recipient, label or template into an environment disclosure.
"""
from __future__ import annotations

import copy
from email.utils import getaddresses
import hashlib
import os
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .. import config

TOPICS = ("violations", "parking", "camera_offline", "camera_recovered")
CHANNELS = ("telegram", "gmail", "whatsapp")
Topic = Literal["violations", "parking", "camera_offline", "camera_recovered"]


def public_text(value: str, *, name: str = "value") -> str:
    if value.lstrip().startswith("ENV:") or any(ord(ch) < 32 for ch in value):
        raise ValueError(f"Invalid public {name}")
    return value


def normalize_target(channel: str, target: str) -> str:
    target = public_text(target.strip(), name="recipient")
    if channel == "telegram":
        if not re.fullmatch(r"(?:-?[1-9][0-9]{0,19}|@[A-Za-z][A-Za-z0-9_]{4,31})", target):
            raise ValueError("Укажите числовой chat ID Telegram или @имя канала")
        return target.lower() if target.startswith("@") else target
    if channel in ("gmail", "email"):
        # A destination is one mailbox, never a comma-separated list or header.
        if (len(target) > 254 or not re.fullmatch(
                r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", target)
                or ".." in target or target.startswith(".") or ".@" in target):
            raise ValueError("Укажите один адрес электронной почты")
        local, domain = target.rsplit("@", 1)
        if any(not part or part.startswith("-") or part.endswith("-") for part in domain.split(".")):
            raise ValueError("Некорректный домен получателя")
        return local + "@" + domain.lower()
    if channel == "whatsapp":
        compact = "".join(ch for ch in target if ch not in "()-" and not ch.isspace())
        if re.fullmatch(r"8[67][0-9]{9}", compact):
            compact = "7" + compact[1:]
        elif compact.startswith("8"):
            raise ValueError("Укажите код страны со знаком + или 11 цифр казахстанского номера")
        digits = compact.removeprefix("+")
        if (not re.fullmatch(r"[1-9][0-9]{6,14}", digits)
                or digits.startswith("7") and len(digits) != 11):
            raise ValueError("Проверьте код страны и длину номера WhatsApp. Пример: +7 701 234 56 78")
        return digits
    raise ValueError("Unsupported channel")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Recipient(_Strict):
    id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    label: str = Field(default="", max_length=100)
    target: str = Field(min_length=1, max_length=254)
    topics: list[Topic] = Field(default_factory=lambda: list(TOPICS), min_length=1, max_length=4)
    enabled: bool = True

    @field_validator("label", "target")
    @classmethod
    def no_references_or_controls(cls, value):
        return public_text(value.strip())

    @field_validator("topics")
    @classmethod
    def unique_topics(cls, value):
        if len(value) != len(set(value)):
            raise ValueError("Темы уведомлений не должны повторяться")
        return value


class Recipients(_Strict):
    telegram: list[Recipient] = Field(default_factory=list, max_length=100)
    gmail: list[Recipient] = Field(default_factory=list, max_length=100)
    whatsapp: list[Recipient] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def destinations(self):
        for channel in CHANNELS:
            ids, targets = set(), set()
            for recipient in getattr(self, channel):
                recipient.target = normalize_target(channel, recipient.target)
                # Gmail and practical team mailbox addresses are compared
                # without case; spelling cannot create duplicate deliveries.
                identity = recipient.target.casefold()
                if recipient.id in ids or identity in targets:
                    raise ValueError("Получатели одного канала не должны повторяться")
                ids.add(recipient.id)
                targets.add(identity)
        return self


class WhatsAppSettings(_Strict):
    template_name: str = Field(default="", max_length=512, pattern=r"^[a-z0-9_]*$")
    language: str = Field(default="ru", min_length=2, max_length=12, pattern=r"^[a-z]{2,3}(?:_[A-Z]{2})?$")


class NotificationSettings(_Strict):
    telegram_enabled: bool = False
    gmail_enabled: bool = False
    whatsapp_enabled: bool = False
    recipients: Recipients = Field(default_factory=Recipients)
    whatsapp: WhatsAppSettings = Field(default_factory=WhatsAppSettings)

    @model_validator(mode="after")
    def require_destinations(self):
        for channel in CHANNELS:
            if getattr(self, channel + "_enabled") and not any(r.enabled for r in getattr(self.recipients, channel)):
                raise ValueError("Для включённой платформы нужен хотя бы один включённый получатель")
        if self.whatsapp_enabled and not self.whatsapp.template_name:
            raise ValueError("Для WhatsApp укажите имя одобренного шаблона")
        return self


def read_raw_notifications(*, refresh: bool = True) -> dict:
    if refresh:
        config.load(force=True)
    raw = config.raw_settings()
    value = raw.get("notifications", {})
    if not isinstance(value, dict):
        raise ValueError("Invalid notification configuration")
    return copy.deepcopy(value)


def legacy_value(raw: dict, key: str, environment_name: str) -> str:
    """Only the named legacy environment reference may supply this field."""
    value = raw.get(key, "")
    if not isinstance(value, str):
        return ""
    if value.startswith("ENV:"):
        return os.environ.get(environment_name, "") if value == "ENV:" + environment_name else ""
    return value or os.environ.get(environment_name, "")


def credentials(channel: str, raw: dict | None = None) -> dict:
    raw = read_raw_notifications(refresh=False) if raw is None else raw
    if channel == "telegram":
        return {"token": legacy_value(raw, "telegram_bot_token", "TELEGRAM_BOT_TOKEN")}
    if channel == "gmail":
        return {"user": os.environ.get("GMAIL_USERNAME", ""),
                "password": os.environ.get("GMAIL_APP_PASSWORD", "")}
    if channel == "whatsapp":
        return {"token": os.environ.get("WHATSAPP_ACCESS_TOKEN", ""),
                "phone_number_id": os.environ.get("WHATSAPP_PHONE_NUMBER_ID", ""),
                "api_version": os.environ.get("WHATSAPP_API_VERSION", "")}
    return {}


def configured_credentials(channel: str, raw: dict, *, values: dict | None = None) -> tuple[bool, list[str]]:
    if values is None:
        values = credentials(channel, raw)
    variables = {
        "telegram": {"token": "TELEGRAM_BOT_TOKEN"},
        "gmail": {"user": "GMAIL_USERNAME", "password": "GMAIL_APP_PASSWORD"},
        "whatsapp": {"token": "WHATSAPP_ACCESS_TOKEN", "phone_number_id": "WHATSAPP_PHONE_NUMBER_ID",
                     "api_version": "WHATSAPP_API_VERSION"},
    }[channel]
    missing = [variables[key] for key, value in values.items() if not value]
    if channel == "gmail" and values["user"]:
        try:
            normalize_target("gmail", values["user"])
        except ValueError:
            missing.append("GMAIL_USERNAME (email)")
    if channel == "whatsapp":
        if values["phone_number_id"] and not re.fullmatch(r"[0-9]{1,30}", values["phone_number_id"]):
            missing.append("WHATSAPP_PHONE_NUMBER_ID (numeric)")
        if values["api_version"] and not re.fullmatch(r"v[1-9][0-9]?\.0", values["api_version"]):
            missing.append("WHATSAPP_API_VERSION (vNN.0)")
    return not missing, missing


def export_admin_settings(raw_notifications: dict) -> dict:
    """Return editable fields and local readiness, never a token or password.

    Legacy settings may have an enabled channel but no new recipient list. They
    are shown honestly; the admin must add explicit routes before saving them.
    """
    raw = raw_notifications
    from .. import team
    managed = team.has_directory(raw)
    recipients = Recipients.model_validate(team.generated_recipients(raw) if managed else raw.get("recipients", {}))
    whatsapp = WhatsAppSettings.model_validate(raw.get("whatsapp", {}))
    result = {channel + "_enabled": bool(raw.get(channel + "_enabled", False)) for channel in CHANNELS}
    result.update(recipients=recipients.model_dump(), whatsapp=whatsapp.model_dump(), team_managed=managed,
                  legacy_email_enabled=bool(raw.get("email_enabled", False)), readiness={})
    for channel in CHANNELS:
        present, missing = configured_credentials(channel, raw)
        count = sum(r.enabled for r in getattr(recipients, channel))
        if count == 0:
            missing.append("recipients")
        if channel == "whatsapp" and not whatsapp.template_name:
            missing.append("approved_template")
        result["readiness"][channel] = {
            "configuration_complete": not missing,
            "credentials_present": present,
            "recipient_count": count,
            "missing": missing,
            "delivery_verified": False,
        }
    return result


def recipients_for(raw: dict, channel: str, topic: str) -> list[dict]:
    if topic not in TOPICS or not raw.get(channel + "_enabled"):
        return []
    from .. import team
    groups = team.generated_recipients(raw) if team.has_directory(raw) else raw.get("recipients", {})
    if not isinstance(groups, dict):
        raise ValueError("Invalid recipients configuration")
    if channel in CHANNELS and channel in groups:
        parsed = Recipients.model_validate({channel: groups[channel]})
        return [{"key": item.id, "target": item.target, "label": item.label}
                for item in getattr(parsed, channel) if item.enabled and topic in item.topics]
    # Existing installations keep their explicitly configured legacy channel.
    # New admin saves materialize all three lists, making an empty list explicit.
    if channel == "telegram":
        target = legacy_value(raw, "telegram_chat_id", "TELEGRAM_CHAT_ID")
        return [{"key": "legacy", "target": target, "label": "Telegram (прежние настройки)"}]
    if channel == "email":
        smtp = raw.get("smtp", {})
        target = legacy_value(smtp, "to", "SMTP_TO")
        if not target:
            return [{"key": "legacy", "target": "", "label": "SMTP (прежние настройки)"}]
        public_text(target, name="legacy recipient list")
        if len(target) > 30000:
            raise ValueError("Too many legacy recipients")
        parsed = getaddresses([target])
        if not parsed or len(parsed) > 100:
            raise ValueError("Invalid legacy recipient list")
        result, seen = [], set()
        for _, address in parsed:
            address = normalize_target("email", address)
            identity = address.casefold()
            if identity in seen:
                continue
            seen.add(identity)
            # Independent stable identity lets removing one mailbox revoke
            # only that job, without invalidating other team members.
            key = "legacy-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
            result.append({"key": key, "target": address, "label": "SMTP (прежние настройки)"})
        return result
    return []


def test_routes(raw: dict, channel: str) -> dict:
    """Allow a one-off test of a saved route before enabling live notifications."""
    enabled = {**raw, channel + "_enabled": True}
    routes = {}
    for topic in TOPICS:
        for recipient in recipients_for(enabled, channel, topic):
            try:
                normalize_target(channel, recipient["target"])
            except ValueError:
                continue
            routes.setdefault(recipient["key"], {**recipient, "topic": topic})
    return routes
