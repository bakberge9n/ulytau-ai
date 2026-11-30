"""Bind a team's private Telegram recipient through a short-lived /start proof.

Only the administrator can invoke the HTTP endpoints mounting these functions.
No message is sent, webhook changed, update acknowledged or update offset moved.
The start nonce is returned once in the recipient link; persistence keeps its hash.
"""
from __future__ import annotations

from collections import deque
import hashlib
import hmac
import http.client
import json
import math
import re
import secrets
import ssl
import threading
import time

from . import settings

LINK_SECONDS = 15 * 60
MAX_RESPONSE_BYTES = 512 * 1024
REQUEST_TIMEOUT = 8
_TOKEN = re.compile(r"[1-9][0-9]{0,19}:[A-Za-z0-9_-]{20,200}\Z")
_USERNAME = re.compile(r"@?([A-Za-z][A-Za-z0-9_]{4,31})\Z")
_CODE = re.compile(r"ylg_[A-Za-z0-9_-]{43}\Z")
_HASH = re.compile(r"[a-f0-9]{64}\Z")
_METHODS = frozenset({"getMe", "getWebhookInfo", "getUpdates"})

_ERRORS = {
    "missing_credentials": (503, "Бот Telegram ещё не настроен на сервере."),
    "invalid_credentials": (503, "Проверьте настройки токена бота Telegram на сервере."),
    "bot_auth_failed": (503, "Telegram не подтвердил токен бота. Проверьте настройки отправителя."),
    "provider_unavailable": (503, "Telegram временно недоступен. Повторите проверку позже."),
    "provider_rejected": (502, "Telegram отклонил проверку. Проверьте настройки бота."),
    "invalid_provider_response": (502, "Telegram вернул неожиданный ответ. Подключение не подтверждено."),
    "redirect_refused": (502, "Telegram перенаправил запрос. Подключение остановлено без передачи токена."),
    "rate_limited": (429, "Слишком частая проверка Telegram. Подождите и повторите."),
    "webhook_active": (409, "У бота настроено другое подключение webhook. Используйте отдельного бота для уведомлений."),
    "polling_conflict": (409, "Обновления этого бота уже получает другое подключение. Используйте отдельного бота."),
    "username_required": (422, "Укажите личное имя пользователя Telegram вида @username."),
    "member_unavailable": (409, "Сотрудник должен быть включён, а Telegram выбран среди его платформ."),
    "member_changed": (409, "Карточка сотрудника изменилась. Создайте новую ссылку Telegram."),
    "pending_missing": (409, "Сначала создайте ссылку подключения Telegram для этого сотрудника."),
    "link_expired": (410, "Срок ссылки Telegram истёк. Создайте новую ссылку."),
    "bot_changed": (409, "Настройки бота изменились. Создайте новую ссылку подключения."),
    "invalid_clock": (503, "Проверьте время сервера перед подключением Telegram."),
    "ambiguous_identity": (409, "Получены противоречивые подтверждения Telegram. Создайте новую ссылку."),
    "queue_full": (409, "Подтверждение не найдено в первых 100 сообщениях бота. Очередь может быть занята другим подключением; используйте отдельного бота."),
}


class BindingError(ValueError):
    """An allowlisted public error, never a provider response or secret URL."""

    def __init__(self, code: str, *, retry_after: int | None = None):
        if code not in _ERRORS:
            code = "invalid_provider_response"
        self.code = code
        self.status, message = _ERRORS[code]
        self.retry_after = retry_after
        super().__init__(message)


class _ActionLimiter:
    """Bounded process-local protection for administrator-triggered requests."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.Lock()
        self.last: dict[tuple[str, str, str], float] = {}
        self.recent: deque[float] = deque()

    def acquire(self, action: str, member_id: str, credential_fingerprint: str):
        now = self.clock()
        interval = 30 if action == "start" else 3
        key = (action, member_id, credential_fingerprint)
        with self.lock:
            self.last = {item: stamp for item, stamp in self.last.items() if 0 <= now - stamp < 300}
            while self.recent and (now - self.recent[0] >= 60 or now < self.recent[0]):
                self.recent.popleft()
            previous = self.last.get(key)
            if previous is not None and now - previous < interval:
                raise BindingError("rate_limited", retry_after=max(1, math.ceil(interval - (now - previous))))
            if len(self.recent) >= 120 or (key not in self.last and len(self.last) >= 512):
                raise BindingError("rate_limited", retry_after=60)
            self.last[key] = now
            self.recent.append(now)


_limits = _ActionLimiter()


def _clock(now: float | None) -> float:
    value = time.time() if now is None else now
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise BindingError("invalid_clock")
    return value


def _username(value: str) -> str:
    match = _USERNAME.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise BindingError("username_required")
    return "@" + match.group(1).lower()


def _fingerprint(token: str) -> str:
    return hashlib.sha256(("ylg-telegram-bot-v1\0" + token).encode("utf-8")).hexdigest()


def _token(value: str | None = None) -> str:
    if value is None:
        raw = settings.read_raw_notifications(refresh=True)
        value = settings.credentials("telegram", raw).get("token", "")
    if not value:
        raise BindingError("missing_credentials")
    if not isinstance(value, str) or not _TOKEN.fullmatch(value):
        raise BindingError("invalid_credentials")
    return value


def _retry_after(value) -> int:
    if type(value) in (int, float) and math.isfinite(value):
        return min(3600, max(1, math.ceil(value)))
    return 30


def _api(method: str, token: str, parameters: dict | None = None):
    """Use one fixed TLS host, no redirects and a bounded read. Never log URLs."""
    if method not in _METHODS:
        raise ValueError("Unsupported Telegram binding method")
    token = _token(token)
    connection = None
    try:
        connection = http.client.HTTPSConnection(
            "api.telegram.org", timeout=REQUEST_TIMEOUT, context=ssl.create_default_context())
        connection.request("POST", f"/bot{token}/{method}",
                           body=json.dumps(parameters or {}).encode("utf-8"),
                           headers={"Content-Type": "application/json", "Accept": "application/json"})
        response = connection.getresponse()
        # http.client does not follow redirects. In particular it never sends
        # the bot token embedded in the path to a Location supplied by a server.
        if 300 <= response.status < 400:
            raise BindingError("redirect_refused")
        body = response.read(MAX_RESPONSE_BYTES + 1)
        if len(body) > MAX_RESPONSE_BYTES:
            raise BindingError("invalid_provider_response")
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeError, RecursionError):
            raise BindingError("invalid_provider_response") from None
        if not isinstance(payload, dict):
            raise BindingError("invalid_provider_response")
        code = response.status if response.status != 200 else payload.get("error_code")
        if code == 429:
            params = payload.get("parameters")
            delay = params.get("retry_after") if isinstance(params, dict) else None
            raise BindingError("rate_limited", retry_after=_retry_after(delay))
        if code in (401, 403):
            raise BindingError("bot_auth_failed")
        if code == 409:
            raise BindingError("polling_conflict")
        if response.status >= 500:
            raise BindingError("provider_unavailable")
        if response.status != 200 or payload.get("ok") is not True:
            raise BindingError("provider_rejected")
        if "result" not in payload:
            raise BindingError("invalid_provider_response")
        return payload["result"]
    except BindingError:
        raise
    except Exception:
        # Connection exceptions may contain a token-bearing request path.
        # Do not propagate their text, repr, traceback chaining or provider body.
        raise BindingError("provider_unavailable") from None
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass


def _positive_id(value) -> bool:
    return type(value) is int and 0 < value < 2 ** 52


def _bot(token: str) -> dict:
    result = _api("getMe", token)
    if (not isinstance(result, dict) or not _positive_id(result.get("id"))
            or result.get("is_bot") is not True
            or str(result["id"]) != token.split(":", 1)[0]):
        raise BindingError("invalid_provider_response")
    names = [result.get("username")]
    active = result.get("active_usernames")
    if isinstance(active, list):
        names.extend(active[:100])
    username = next((name for name in names if isinstance(name, str)
                     and _USERNAME.fullmatch(name) and not name.startswith("@")), None)
    if username is None:
        raise BindingError("invalid_provider_response")
    return {"bot_id": str(result["id"]), "bot_username": username}


def _no_webhook(token: str) -> None:
    result = _api("getWebhookInfo", token)
    if not isinstance(result, dict) or not isinstance(result.get("url"), str):
        raise BindingError("invalid_provider_response")
    if result["url"]:
        raise BindingError("webhook_active")


def _subject(member_id: str, username: str, generation: int) -> str:
    if (not isinstance(member_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", member_id)
            or type(generation) is not int or generation < 0):
        raise BindingError("member_changed")
    return _username(username)


def begin(member_id: str, username: str, *, generation: int,
          previous_pending: dict | None = None, now: float | None = None,
          token: str | None = None) -> dict:
    """Prepare a link outside the settings lock; caller must persist via CAS."""
    username = _subject(member_id, username, generation)
    stamp = _clock(now)
    if previous_pending is not None and not isinstance(previous_pending, dict):
        raise BindingError("pending_missing")
    previous_time = (previous_pending or {}).get("created_t")
    if type(previous_time) in (int, float) and math.isfinite(previous_time):
        if stamp < previous_time:
            raise BindingError("invalid_clock")
        if stamp - previous_time < 30:
            raise BindingError("rate_limited", retry_after=math.ceil(30 - (stamp - previous_time)))
    token = _token(token)
    fingerprint = _fingerprint(token)
    _limits.acquire("start", member_id, fingerprint)
    bot = _bot(token)
    _no_webhook(token)
    code = "ylg_" + secrets.token_urlsafe(32)
    # The link is a private proof for one expected username. The code is never
    # saved in config, and GET endpoints must not export the pending structure.
    created = int(_clock(now))
    pending = {"nonce_hash": hashlib.sha256(code.encode("ascii")).hexdigest(),
               "member_id": member_id, "username": username, "generation": generation,
               **bot, "credential_fingerprint": fingerprint,
               "created_t": created, "expires_t": created + LINK_SECONDS}
    public = {"url": f"https://t.me/{bot['bot_username']}?start={code}",
              "bot_username": bot["bot_username"], "expires_t": pending["expires_t"]}
    return {"public": public, "pending": pending}


def _pending(member_id: str, username: str, generation: int, pending: dict | None,
             now: float) -> dict:
    username = _subject(member_id, username, generation)
    if not isinstance(pending, dict):
        raise BindingError("pending_missing")
    if (pending.get("member_id") != member_id or pending.get("username") != username
            or type(pending.get("generation")) is not int
            or pending.get("generation") != generation):
        raise BindingError("member_changed")
    created, expires = pending.get("created_t"), pending.get("expires_t")
    if (type(created) is not int or type(expires) is not int or created <= 0
            or expires - created != LINK_SECONDS
            or not isinstance(pending.get("nonce_hash"), str)
            or not _HASH.fullmatch(pending["nonce_hash"])
            or not isinstance(pending.get("credential_fingerprint"), str)
            or not _HASH.fullmatch(pending["credential_fingerprint"])
            or not isinstance(pending.get("bot_id"), str)
            or not re.fullmatch(r"[1-9][0-9]{0,15}", pending["bot_id"])
            or int(pending["bot_id"]) >= 2 ** 52
            or not isinstance(pending.get("bot_username"), str)
            or not _USERNAME.fullmatch(pending["bot_username"])
            or pending["bot_username"].startswith("@")):
        raise BindingError("pending_missing")
    if now < created - 30:
        raise BindingError("invalid_clock")
    if now >= expires:
        raise BindingError("link_expired")
    return pending


def proof_from_updates(member_id: str, username: str, pending: dict, updates: list,
                       *, generation: int, now: float | None = None) -> dict | None:
    """Pick only a fresh direct private /start proof for this exact identity."""
    stamp = _clock(now)
    pending = _pending(member_id, username, generation, pending, stamp)
    if not isinstance(updates, list) or len(updates) > 100:
        raise BindingError("invalid_provider_response")
    matches = set()
    for update in updates:
        message = update.get("message") if isinstance(update, dict) else None
        if not isinstance(message, dict):
            continue
        # A forward, business/guest message or edit is not a direct action in
        # this bot's private chat, even when it includes copied command text.
        if any(key in message for key in ("forward_origin", "forward_from", "forward_date",
                                         "forward_from_chat", "forward_sender_name", "forward_signature",
                                         "edit_date", "sender_chat", "via_bot", "business_connection_id",
                                         "guest_query_id", "guest_bot_caller_user", "guest_bot_caller_chat")):
            continue
        if message.get("is_automatic_forward") or message.get("is_from_offline"):
            continue
        chat, sender = message.get("chat"), message.get("from")
        if (not isinstance(chat, dict) or not isinstance(sender, dict)
                or chat.get("type") != "private" or not _positive_id(chat.get("id"))
                or not _positive_id(sender.get("id")) or sender["id"] != chat["id"]
                or sender.get("is_bot") is not False):
            continue
        sender_name = sender.get("username")
        if not isinstance(sender_name, str) or "@" + sender_name.casefold() != pending["username"]:
            continue
        if "username" in chat and (not isinstance(chat["username"], str)
                                    or "@" + chat["username"].casefold() != pending["username"]):
            continue
        sent = message.get("date")
        if (type(sent) is not int or sent < pending["created_t"] - 30
                or sent > min(stamp + 30, pending["expires_t"])):
            continue
        text = message.get("text")
        if not isinstance(text, str) or not text.startswith("/start ") or len(text) > 80:
            continue
        code = text[7:]
        if not _CODE.fullmatch(code):
            continue
        digest = hashlib.sha256(code.encode("ascii")).hexdigest()
        if not hmac.compare_digest(digest, pending["nonce_hash"]):
            continue
        matches.add(str(chat["id"]))
    if len(matches) > 1:
        raise BindingError("ambiguous_identity")
    if not matches:
        return None
    return {"chat_id": matches.pop(), "bot_id": pending["bot_id"],
            "username": pending["username"], "bot_username": pending["bot_username"],
            "verified_t": int(stamp), "credential_fingerprint": pending["credential_fingerprint"]}


def check(member_id: str, username: str, pending: dict | None, *, generation: int,
          now: float | None = None, token: str | None = None) -> dict | None:
    stamp = _clock(now)
    pending = _pending(member_id, username, generation, pending, stamp)
    token = _token(token)
    fingerprint = _fingerprint(token)
    if not hmac.compare_digest(fingerprint, pending["credential_fingerprint"]):
        raise BindingError("bot_changed")
    _limits.acquire("check", member_id, fingerprint)
    bot = _bot(token)
    if bot["bot_id"] != pending.get("bot_id"):
        raise BindingError("bot_changed")
    _no_webhook(token)
    updates = _api("getUpdates", token, {"limit": 100, "timeout": 0})
    # HTTP may finish on the far side of the expiry boundary. Re-check time
    # after the last network operation, then let the persistence CAS check it
    # once more under the settings lock.
    binding = proof_from_updates(member_id, username, pending, updates,
                                 generation=generation, now=_clock(now))
    if binding is None and len(updates) == 100:
        raise BindingError("queue_full")
    return binding


def pending_current(pending: dict | None, raw_notifications: dict, *, member_id: str,
                    username: str, generation: int, now: float | None = None) -> bool:
    """Offline CAS/status guard using the current sender and member identity."""
    if not isinstance(raw_notifications, dict):
        return False
    try:
        pending = _pending(member_id, username, generation, pending, _clock(now))
        token = _token(settings.credentials("telegram", raw_notifications).get("token", ""))
        return (pending["bot_id"] == token.split(":", 1)[0]
                and hmac.compare_digest(pending["credential_fingerprint"], _fingerprint(token)))
    except (BindingError, ValueError, TypeError):
        return False


def binding_current(binding: dict | None, raw_notifications: dict) -> bool:
    """Offline routing guard: a rotated sender credential invalidates binding."""
    if not isinstance(binding, dict) or not isinstance(raw_notifications, dict):
        return False
    try:
        token = _token(settings.credentials("telegram", raw_notifications).get("token", ""))
        username = _username(binding.get("username"))
        chat_id = binding.get("chat_id")
        verified = binding.get("verified_t")
        fingerprint = binding.get("credential_fingerprint")
        return (isinstance(chat_id, str) and bool(re.fullmatch(r"[1-9][0-9]{0,15}", chat_id))
                and int(chat_id) < 2 ** 52 and username == binding["username"]
                and binding.get("bot_id") == token.split(":", 1)[0]
                and type(verified) is int and verified > 0
                and isinstance(fingerprint, str) and bool(_HASH.fullmatch(fingerprint))
                and hmac.compare_digest(fingerprint, _fingerprint(token)))
    except (BindingError, ValueError, TypeError):
        return False


def _active(context: dict) -> None:
    if context.get("enabled") is not True or context.get("selected") is not True:
        raise BindingError("member_unavailable")
    _username(context.get("username"))


def start(member_id: str, expected_revision: str) -> tuple[dict, str]:
    """Endpoint service: read context, do bounded network I/O, persist by CAS."""
    from .. import team
    context, revision = team.telegram_context(member_id, expected_revision)
    _active(context)
    prepared = begin(member_id, context["username"], generation=context["generation"],
                     previous_pending=context.get("pending"),
                     token=settings.credentials("telegram", context["raw_notifications"]).get("token", ""))
    result, new_revision = team.save_pending(member_id, prepared["pending"],
                                             expected_revision=revision, generation=context["generation"])
    return {**result, "status": "pending", **prepared["public"]}, new_revision


def confirm(member_id: str, expected_revision: str) -> tuple[dict, str]:
    """No success is reported until the verified binding has committed."""
    from .. import team
    context, revision = team.telegram_context(member_id, expected_revision)
    _active(context)
    if not context.get("pending") and binding_current(context.get("binding"), context["raw_notifications"]):
        return {"status": "verified", "message": "Личный чат Telegram уже привязан."}, revision
    verified = check(member_id, context["username"], context.get("pending"),
                     generation=context["generation"],
                     token=settings.credentials("telegram", context["raw_notifications"]).get("token", ""))
    if verified is None:
        return {"status": "waiting", "expires_t": context["pending"]["expires_t"],
                "message": "Ожидается команда Start от указанного сотрудника по созданной ссылке."}, revision
    result, new_revision = team.bind(member_id, verified, expected_revision=revision,
                                    generation=context["generation"],
                                    expected_nonce_hash=context["pending"]["nonce_hash"])
    return {**result, "status": "verified", "message": "Личный чат Telegram привязан. Отправка сообщений здесь не проверялась."}, new_revision
