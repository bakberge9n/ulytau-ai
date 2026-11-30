"""Administrative notification contacts, independent of login accounts/roles.

The directory owns stable per-platform route IDs. Existing delivery snapshots
remain immutable; outbox authorization revokes them when directory routes change.
All writes are compare-and-replace callbacks over one supplied RAW config snapshot.
"""
from __future__ import annotations

import copy
import re
from typing import Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError, field_validator

from . import config
from .notify import settings as routes

Channel = Literal["telegram", "gmail", "whatsapp"]
DutyRole = Literal["operator", "inspector", "admin", "technician", "other"]
MAX_MEMBERS = 300
_LABELS = {"telegram": "Telegram", "gmail": "Gmail", "whatsapp": "WhatsApp"}
_LEGACY_NAMESPACE = uuid.UUID("fcf66a96-f604-4a3f-8b38-145cb0c534ac")
_EDITABLE = ("name", "role", "enabled", "contacts", "platforms", "topics")


class TeamError(ValueError):
    def __init__(self, code: str, message: str, status_code: int = 422):
        self.code, self.message = code, message
        self.status_code = self.status = status_code
        super().__init__(message)


def _invalid():
    return TeamError("team_configuration_invalid", "Справочник команды содержит некорректные данные")


def normalize_phone(value: str) -> str:
    value = routes.public_text(value.strip(), name="phone")
    if not value:
        return ""
    # Presentation separators are accepted, while extensions and ambiguous
    # punctuation are rejected rather than silently removed.
    value = "".join(ch for ch in value if ch not in "()-" and not ch.isspace())
    if not re.fullmatch(r"\+?[0-9]+", value):
        raise ValueError("Укажите международный телефон без добавочного номера")
    if len(value) == 11 and value.startswith("8"):
        value = "7" + value[1:]  # Kazakhstan's domestic trunk prefix.
    return "+" + routes.normalize_target("whatsapp", value)


def normalize_username(value: str) -> str:
    value = routes.public_text(value.strip(), name="Telegram username")
    if not value:
        return ""
    value = value if value.startswith("@") else "@" + value
    if not re.fullmatch(r"@[A-Za-z][A-Za-z0-9_]{4,31}", value):
        raise ValueError("Укажите личный Telegram username в формате @username")
    return value.lower()


class Contacts(BaseModel):
    model_config = ConfigDict(extra="forbid")
    gmail: str = Field(default="", max_length=254)
    whatsapp: str = Field(default="", max_length=64)
    telegram_username: str = Field(default="", max_length=33)

    @field_validator("gmail")
    @classmethod
    def gmail_address(cls, value):
        value = routes.public_text(value.strip(), name="email")
        return routes.normalize_target("gmail", value) if value else ""

    @field_validator("whatsapp")
    @classmethod
    def whatsapp_number(cls, value):
        return normalize_phone(value)

    @field_validator("telegram_username")
    @classmethod
    def telegram_name(cls, value):
        return normalize_username(value)


class MemberIn(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    name: str = Field(min_length=1, max_length=100)
    role: DutyRole = "other"
    enabled: StrictBool = True
    contacts: Contacts = Field(default_factory=Contacts)
    platforms: list[Channel] = Field(default_factory=list, max_length=3)
    topics: list[routes.Topic] = Field(default_factory=lambda: ["camera_offline"], min_length=1, max_length=4)

    @field_validator("name")
    @classmethod
    def name_value(cls, value):
        value = routes.public_text(value.strip(), name="member name")
        if not value:
            raise ValueError("Укажите имя участника")
        return value

    @field_validator("platforms", "topics")
    @classmethod
    def no_duplicates(cls, value):
        if len(value) != len(set(value)):
            raise ValueError("Значения не должны повторяться")
        return value


def has_directory(raw_notifications: dict) -> bool:
    return "team" in raw_notifications


def _route_ids(member_id: str) -> dict:
    return {channel: member_id + "_" + channel for channel in routes.CHANNELS}


def _new_member(payload: dict) -> dict:
    identifier = "tm_" + uuid.uuid4().hex
    return {**copy.deepcopy(payload), "id": identifier, "source": "native", "route_ids": _route_ids(identifier),
            "legacy_telegram_target": "", "telegram_generation": 1, "telegram_pending": None,
            "telegram_binding": None}


def _legacy_members(raw: dict) -> list[dict]:
    try:
        groups = raw.get("recipients", {})
        parsed = routes.Recipients.model_validate(groups)
        originals = {channel: [item.model_dump() for item in getattr(parsed, channel)] for channel in routes.CHANNELS}
        if "telegram" not in groups:
            target = routes.legacy_value(raw, "telegram_chat_id", "TELEGRAM_CHAT_ID")
            if target:
                originals["telegram"].append({"id": "legacy", "target": routes.normalize_target("telegram", target),
                    "label": "Telegram из прежних настроек", "enabled": True, "topics": list(routes.TOPICS)})
        result = []
        for channel in routes.CHANNELS:
            for old in originals[channel]:
                identifier = "tm_" + uuid.uuid5(_LEGACY_NAMESPACE, channel + ":" + old["id"]).hex
                contacts = {"gmail": "", "whatsapp": "", "telegram_username": ""}
                if channel == "gmail":
                    contacts["gmail"] = old["target"]
                elif channel == "whatsapp":
                    contacts["whatsapp"] = "+" + routes.normalize_target(channel, old["target"])
                member = {"id": identifier, "name": old["label"] or "Получатель " + _LABELS[channel],
                    "role": "other", "enabled": old["enabled"], "contacts": contacts,
                    "platforms": [channel], "topics": old["topics"], "source": "legacy",
                    "route_ids": dict(_route_ids(identifier), **{channel: old["id"]}),
                    "legacy_telegram_target": old["target"] if channel == "telegram" else "",
                    "telegram_generation": 1, "telegram_pending": None, "telegram_binding": None}
                result.append(member)
        return result
    except (ValueError, TypeError, KeyError):
        raise _invalid() from None


def _stored_member(item: dict) -> dict:
    try:
        if not isinstance(item, dict):
            raise ValueError()
        payload = MemberIn.model_validate({key: item[key] for key in _EDITABLE}).model_dump()
        identifier, source, route_ids = item["id"], item["source"], item["route_ids"]
        if (not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,48}", identifier)
                or source not in {"native", "legacy"} or not isinstance(route_ids, dict)
                or set(route_ids) != set(routes.CHANNELS)
                or any(not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value)
                       for value in route_ids.values())):
            raise ValueError()
        generation = item.get("telegram_generation", 1)
        if type(generation) is not int or generation < 1:
            raise ValueError()
        legacy = item.get("legacy_telegram_target", "")
        if not isinstance(legacy, str):
            raise ValueError()
        if legacy:
            legacy = routes.normalize_target("telegram", legacy)
        binding, pending = item.get("telegram_binding"), item.get("telegram_pending")
        if any(value is not None and not isinstance(value, dict) for value in (binding, pending)):
            raise ValueError()
        return {**payload, "id": identifier, "source": source, "route_ids": dict(route_ids),
                "legacy_telegram_target": legacy, "telegram_generation": generation,
                "telegram_pending": copy.deepcopy(pending), "telegram_binding": copy.deepcopy(binding)}
    except (ValueError, TypeError, KeyError):
        raise _invalid() from None


def _members(raw: dict) -> list[dict]:
    if not isinstance(raw, dict):
        raise _invalid()
    if not has_directory(raw):
        result = _legacy_members(raw)
    else:
        directory = raw["team"]
        if (not isinstance(directory, dict) or directory.get("version") != 1
                or not isinstance(directory.get("members"), list)):
            raise _invalid()
        result = [_stored_member(item) for item in directory["members"]]
    _validate_members(result)
    return result


def _validate_members(members):
    if len(members) > MAX_MEMBERS:
        raise TeamError("team_capacity", "В справочнике допускается до 300 участников")
    ids, route_ids, destinations = set(), set(), set()
    for member in members:
        if member["id"] in ids:
            raise _invalid()
        ids.add(member["id"])
        for channel, key in member["route_ids"].items():
            identity = (channel, key)
            if identity in route_ids:
                raise TeamError("duplicate_route", "Участники не могут использовать одинаковый идентификатор маршрута", 409)
            route_ids.add(identity)
        values = []
        contacts = member["contacts"]
        if contacts["gmail"]:
            values.append(("gmail", contacts["gmail"].casefold()))
        if contacts["whatsapp"]:
            values.append(("whatsapp", routes.normalize_target("whatsapp", contacts["whatsapp"])))
        if contacts["telegram_username"]:
            values.append(("telegram_username", contacts["telegram_username"].casefold()))
        legacy = member.get("legacy_telegram_target")
        if legacy:
            values.append(("telegram_username" if legacy.startswith("@") else "telegram_chat", legacy.casefold()))
        binding = member.get("telegram_binding")
        if isinstance(binding, dict) and isinstance(binding.get("chat_id"), (str, int)):
            values.append(("telegram_chat", str(binding["chat_id"])))
        # A legacy route and a later verified copy belonging to this same member
        # are one destination, but sharing it with another member is forbidden.
        for identity in set(values):
            if identity in destinations:
                raise TeamError("duplicate_contact", "Этот контакт уже указан у другого участника команды", 409)
            destinations.add(identity)


def _current_binding(member, raw):
    binding = member.get("telegram_binding")
    if not binding or binding.get("username") != member["contacts"]["telegram_username"]:
        return None
    try:
        from .notify.telegram_binding import binding_current
        return binding if binding_current(binding, raw) else None
    except ImportError:
        return None  # No binding implementation means no verified private route.


def _current_pending(member, raw):
    pending = member.get("telegram_pending")
    if not pending or not member["enabled"] or "telegram" not in member["platforms"]:
        return None
    try:
        from .notify.telegram_binding import pending_current
        return pending if pending_current(pending, raw, member_id=member["id"],
            username=member["contacts"]["telegram_username"], generation=member["telegram_generation"]) else None
    except ImportError:
        return None


def _target(member, channel, raw):
    if channel in {"gmail", "whatsapp"}:
        value = member["contacts"][channel]
        return routes.normalize_target(channel, value) if value else ""
    binding = _current_binding(member, raw)
    if binding:
        return str(binding["chat_id"])
    # Compatibility only: a newly edited username clears this legacy field.
    return member.get("legacy_telegram_target", "")


def _generate(members, raw):
    result = {channel: [] for channel in routes.CHANNELS}
    for member in members:
        for channel in member["platforms"]:
            target = _target(member, channel, raw)
            if target:
                result[channel].append({"id": member["route_ids"][channel], "label": member["name"],
                    "target": target, "topics": list(member["topics"]), "enabled": member["enabled"]})
    try:
        return routes.Recipients.model_validate(result).model_dump()
    except ValidationError:
        raise TeamError("recipient_capacity_or_conflict", "Проверьте уникальность адресатов и лимит 100 получателей на платформу", 409) from None


def generated_recipients(raw_notifications: dict) -> dict:
    return _generate(_members(raw_notifications), raw_notifications)


def guard_recipient_patch(raw_notifications: dict, proposed: dict) -> None:
    if not has_directory(raw_notifications):
        return
    try:
        same = routes.Recipients.model_validate(proposed).model_dump() == generated_recipients(raw_notifications)
    except ValidationError:
        same = False
    if not same:
        raise TeamError("team_managed_recipients", "Контакты управляются на вкладке «Команда». Обновите список участников", 409)


def _public_member(member, raw):
    binding, pending = _current_binding(member, raw), _current_pending(member, raw)
    username, legacy = member["contacts"]["telegram_username"], member.get("legacy_telegram_target", "")
    telegram_status = ("verified" if binding else "legacy" if legacy else "link_pending" if pending
                       else "needs_binding" if username else "missing")
    result = {"id": member["id"], **{key: copy.deepcopy(member[key]) for key in _EDITABLE},
              "source": member["source"], "telegram": {"status": telegram_status,
                  "chat_id": str(binding["chat_id"]) if binding else None,
                  "legacy_target": legacy or None, "link_expires_t": pending["expires_t"] if pending else None},
              "delivery": {}}
    for channel in routes.CHANNELS:
        selected = channel in member["platforms"]
        target = _target(member, channel, raw)
        missing = []
        if not member["enabled"]:
            state = "disabled"
        elif not selected:
            state = "not_selected"
        elif not target:
            missing = ["telegram_binding"] if channel == "telegram" and username else ["contact"]
            state = "binding_required" if missing == ["telegram_binding"] else "contact_missing"
        elif not raw.get(channel + "_enabled"):
            state = "platform_disabled"
        else:
            _, missing = routes.configured_credentials(channel, raw)
            if channel == "whatsapp" and not raw.get("whatsapp", {}).get("template_name"):
                missing.append("approved_template")
            state = "credentials_missing" if missing else "ready"
        result["delivery"][channel] = {"selected": selected, "status": state, "missing": missing}
    return result


def snapshot():
    raw, revision = config.raw_settings_snapshot()
    notifications = raw.get("notifications", {})
    members = _members(notifications)
    return {"members": [_public_member(member, notifications) for member in members],
            "team_managed": has_directory(notifications),
            "legacy_email_enabled": bool(notifications.get("email_enabled", False))}, revision


def _materialize(raw):
    notifications = raw.setdefault("notifications", {})
    members = _members(notifications)
    notifications["team"] = {"version": 1, "members": members}
    return notifications, members


def _find(members, identifier):
    for member in members:
        if member["id"] == identifier:
            return member
    raise TeamError("member_not_found", "Участник команды не найден", 404)


def _finish(notifications, members, member=None):
    _validate_members(members)
    notifications["recipients"] = _generate(members, notifications)
    return {"member": _public_member(member, notifications), "team_managed": True} if member is not None else None


def create(data, *, expected_revision):
    payload = (data if isinstance(data, MemberIn) else MemberIn.model_validate(data)).model_dump()
    def change(raw):
        notifications, members = _materialize(raw)
        member = _new_member(payload)
        members.append(member)
        return _finish(notifications, members, member)
    return config.mutate_raw_settings(change, expected_revision)


def update(identifier, data, *, expected_revision):
    payload = (data if isinstance(data, MemberIn) else MemberIn.model_validate(data)).model_dump()
    def change(raw):
        notifications, members = _materialize(raw)
        member = _find(members, identifier)
        username_changed = payload["contacts"]["telegram_username"] != member["contacts"]["telegram_username"]
        member.update(copy.deepcopy(payload))
        member["telegram_generation"] += 1
        member["telegram_pending"] = None
        if username_changed:
            member["telegram_binding"] = None
            member["legacy_telegram_target"] = ""
        return _finish(notifications, members, member)
    return config.mutate_raw_settings(change, expected_revision)


def delete(identifier, *, expected_revision):
    def change(raw):
        notifications, members = _materialize(raw)
        member = _find(members, identifier)
        members.remove(member)
        _finish(notifications, members)
        return {"ok": True, "id": identifier}
    return config.mutate_raw_settings(change, expected_revision)


def telegram_context(identifier, expected_revision=None):
    raw, revision = config.raw_settings_snapshot()
    if expected_revision is not None and expected_revision != revision:
        raise config.SettingsConflict("Настройки изменились. Обновите список команды")
    notifications = raw.get("notifications", {})
    member = _find(_members(notifications), identifier)
    return {"member_id": member["id"], "username": member["contacts"]["telegram_username"],
            "enabled": member["enabled"], "selected": "telegram" in member["platforms"],
            "generation": member["telegram_generation"], "pending": copy.deepcopy(member["telegram_pending"]),
            "binding": copy.deepcopy(member["telegram_binding"]), "raw_notifications": copy.deepcopy(notifications)}, revision


def _binding_member(raw, identifier, generation):
    notifications, members = _materialize(raw)
    member = _find(members, identifier)
    if (member["telegram_generation"] != generation or not member["enabled"]
            or "telegram" not in member["platforms"] or not member["contacts"]["telegram_username"]):
        raise TeamError("telegram_binding_conflict", "Участник изменён или отключён. Создайте новую ссылку подтверждения", 409)
    return notifications, members, member


def save_pending(identifier, pending, expected_revision, generation):
    def change(raw):
        notifications, members, member = _binding_member(raw, identifier, generation)
        candidate = dict(member, telegram_pending=copy.deepcopy(pending))
        if not _current_pending(candidate, notifications):
            raise TeamError("telegram_binding_conflict", "Ссылка подтверждения устарела. Создайте новую ссылку", 409)
        member["telegram_pending"] = copy.deepcopy(pending)
        return _finish(notifications, members, member)
    return config.mutate_raw_settings(change, expected_revision)


def bind(identifier, binding, expected_revision, generation, expected_nonce_hash):
    def change(raw):
        notifications, members, member = _binding_member(raw, identifier, generation)
        pending = _current_pending(member, notifications)
        candidate = dict(member, telegram_binding=copy.deepcopy(binding))
        if (not pending or not isinstance(expected_nonce_hash, str)
                or pending.get("nonce_hash") != expected_nonce_hash or not _current_binding(candidate, notifications)
                or any(pending.get(key) != binding.get(key) for key in ("bot_id", "credential_fingerprint"))):
            raise TeamError("telegram_binding_conflict", "Подтверждение не соответствует текущему участнику и боту", 409)
        member["telegram_binding"] = copy.deepcopy(binding)
        member["telegram_pending"] = None
        member["legacy_telegram_target"] = ""
        return _finish(notifications, members, member)
    return config.mutate_raw_settings(change, expected_revision)


def reset_binding(identifier, *, expected_revision):
    def change(raw):
        notifications, members = _materialize(raw)
        member = _find(members, identifier)
        member["telegram_generation"] += 1
        member["telegram_pending"] = member["telegram_binding"] = None
        member["legacy_telegram_target"] = ""
        return _finish(notifications, members, member)
    return config.mutate_raw_settings(change, expected_revision)
