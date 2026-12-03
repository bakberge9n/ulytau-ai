"""Parse operator requests into a bounded, read-only plan."""

import json
import os
import re
import secrets
import threading
import time
from collections import OrderedDict, deque
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from pydantic import BaseModel, ConfigDict, Field


Action = Literal["help", "navigate", "fleet", "cameras", "violations", "card", "report", "incident_report", "parking_report", "share_report",
                 "inspect_report", "stop_sharing", "share_card"]
Section = Literal["cameras", "map", "violations", "incidents", "reports", "timing", "add_camera",
                  "streams", "phone_pairing", "zones", "delete_camera", "camera_settings", "vehicle_search"]
Period = Literal["all", "today", "yesterday", "week", "calendar_week", "previous_week", "hour", "month",
                 "calendar_month", "previous_month"]
LOCAL_ZONE = timezone(timedelta(hours=5))
MAX_CAMERA_SELECTION = 50


class Ask(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    question: str = Field(min_length=1, max_length=300)
    use_model: bool = Field(default=False, strict=True)
    dialogue: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{24,48}$")


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    action: Action
    section: Section | None = None
    period: Period = "all"
    event_id: int | None = Field(default=None, ge=1, le=2**53 - 1)
    camera_query: str | None = Field(default=None, min_length=1, max_length=64)
    camera_queries: list[str] = Field(default_factory=list, max_length=MAX_CAMERA_SELECTION)
    all_cameras: bool = False
    camera_state: Literal["all", "offline", "disabled"] = "all"
    event_status: Literal["", "fixed", "detected", "review", "cured", "dismissed"] = ""
    confirmed_only: bool = False
    reference: Literal["camera", "event", "report", "search", "document", "rescope_report", "reperiod_search"] | None = None
    ordinal: int | None = Field(default=None, ge=1, le=8)
    camera_ordinals: list[int] = Field(default_factory=list, max_length=8)
    phones_only: bool = False
    camera_detail: Literal["last_online", "outage_rank"] | None = None
    plate_query: str | None = Field(default=None, min_length=2, max_length=20, pattern=r"^[0-9A-Za-zА-Яа-яЁё -]+$")


class Steps(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    steps: list[Plan] = Field(min_length=1, max_length=3)


@dataclass(frozen=True)
class Context:
    cameras: tuple[str, ...] = ()
    camera: str | None = None
    event: int | None = None
    report: dict | None = None
    search: dict | None = None
    document: dict | None = None
    reports: tuple[dict, ...] = ()

    def camera_at(self, ordinal):
        if ordinal is None:
            return self.camera or (self.cameras[0] if len(self.cameras) == 1 else None)
        numbered = [camera for camera in self.cameras
                    if re.fullmatch(rf"CAM-0*{ordinal}", camera, re.IGNORECASE)]
        positional = self.cameras[ordinal - 1] if ordinal <= len(self.cameras) else None
        # An ordinal within the displayed list refers to its position. Allow
        # an explicit numbered camera shown in a shorter list as a fallback.
        return positional or (numbered[0] if numbered else None)


_dialogues = OrderedDict()
_dialogue_lock = threading.Lock()
_open_turns: dict[tuple[str, str], bool] = {}
CONTEXT_SECONDS = 1800


class DialogueBusy(Exception):
    pass


@contextmanager
def dialogue_turn(actor, key):
    with _dialogue_lock:
        pair = actor, key
        if pair in _open_turns:
            raise DialogueBusy
        entry = _dialogues.get(pair)
        if not entry or time.monotonic() - entry[0] >= CONTEXT_SECONDS:
            key, context = secrets.token_urlsafe(24), Context()
            pair = actor, key
        else:
            context = entry[1]
        _open_turns[pair] = True
    try:
        yield key, context
    finally:
        with _dialogue_lock:
            _open_turns.pop(pair, None)


def remember(actor, key, previous, result, *, searched=False):
    cameras = tuple(result.get("camera_ids") or (item["id"] for item in result.get("cameras", ())))[:8]
    reset_camera = bool(cameras or result.get("all_cameras"))
    focus = result.get("camera_id") or (cameras[0] if len(cameras) == 1 else None)
    events = result.get("events", ())
    event = events[0]["id"] if len(events) == 1 else None
    with _dialogue_lock:
        now = time.monotonic()
        choices = (previous.cameras if (not reset_camera or len(cameras) == 1 and cameras[0] in previous.cameras)
                   else cameras)
        updated = Context(
            cameras=choices, camera=focus or (None if reset_camera else previous.camera),
            event=event or (None if events else previous.event),
            report=result.get("report_scope") or previous.report,
            search=result.get("search_scope") if searched else previous.search,
            document=result.get("pdf") or previous.document,
            reports=(*previous.reports, result["report_scope"])[-8:]
            if result.get("report_scope") and (not previous.reports or result["report_scope"] != previous.reports[-1])
            else previous.reports,
        )
        if _open_turns.get((actor, key)) is False:
            return updated
        _dialogues[(actor, key)] = (now, updated)
        _dialogues.move_to_end((actor, key))
        while _dialogues and (len(_dialogues) > 512 or now - next(iter(_dialogues.values()))[0] >= CONTEXT_SECONDS):
            _dialogues.popitem(last=False)
        return _dialogues[(actor, key)][1]


def forget(actor, key):
    with _dialogue_lock:
        _dialogues.pop((actor, key), None)
        if (actor, key) in _open_turns:
            _open_turns[(actor, key)] = False


def period_bounds(period: Period, now: datetime | None = None):
    now = now.astimezone(LOCAL_ZONE) if now else datetime.now(LOCAL_ZONE)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "all":
        return None, None
    if period == "yesterday":
        start, end = midnight - timedelta(days=1), midnight
    elif period == "week":
        start, end = midnight - timedelta(days=6), midnight + timedelta(days=1)
    elif period == "month":
        start, end = midnight - timedelta(days=29), midnight + timedelta(days=1)
    elif period in ("calendar_month", "previous_month"):
        first = midnight.replace(day=1)
        if period == "previous_month":
            start, end = (first - timedelta(days=1)).replace(day=1), first
        else:
            start, end = first, (first + timedelta(days=32)).replace(day=1)
    elif period in ("calendar_week", "previous_week"):
        monday = midnight - timedelta(days=midnight.weekday())
        start = monday - (timedelta(days=7) if period == "previous_week" else timedelta())
        end = start + timedelta(days=7)
    elif period == "hour":
        start, end = now - timedelta(hours=1), now
    else:
        start, end = midnight, midnight + timedelta(days=1)
    return start.timestamp(), end.timestamp()


ORDINALS = (r"перв(?:ую|ой|ая|ый)", r"втор(?:ую|ой|ая)", r"трет(?:ью|ьей|ья|ий)",
            r"четв[её]рт(?:ую|ой|ая|ый)", r"пят(?:ую|ой|ая|ый)")
CAMERA_TERM = r"камер|трансляци|телефон"
ISSUE_TERM = r"сбо[ийя]|отключени|обрыв|просто[ийя]"


def local_plan(question: str) -> Plan | None:
    q = question.casefold().replace("пдф", "pdf").replace("нарушеня", "нарушения")
    positions = sorted((match.start(), n) for n, pattern in enumerate(ORDINALS, 1)
                       for match in re.finditer(r"\b" + pattern + r"\b", q))
    ordinals = list(dict.fromkeys(n for _, n in positions))
    ordinal = ordinals[0] if ordinals else None
    camera_ref = "camera" if ordinal or re.search(r"\b(?:е[её]|она|с ней|той камере|по ней|у не[её])\b", q) else None
    camera_detail = "last_online" if re.search(r"когда.*(?:работал|в сети|на связи)", q) else None
    card_match = re.search(r"(?:№\s*|(?:карточк[аиу]|нарушение)\s+(?:номер\s*)?)([1-9]\d{0,11})\b", q)
    all_cameras = bool(re.search(r"\b(?:все камеры|всех камер(?:ах)?|всем камерам|all cameras)\b", q))
    if re.fullmatch(r"(?:open (?:the )?map|картаны (?:аш|көрсет))[.!?]?", q):
        return Plan(action="navigate", section="map")
    if re.fullmatch(r"(?:show (?:offline cameras|camera outages)|істемейтін камераларды көрсет)[.!?]?", q):
        return Plan(action="fleet", camera_state="offline")
    if re.fullmatch(r"(?:open all streams|барлық трансляцияны аш)[.!?]?", q):
        return Plan(action="navigate", section="streams", all_cameras=True)
    if re.fullmatch(r"(?:pdf for (?:the )?last month|соңғы айдың есебін pdf қыл)[.!?]?", q):
        return Plan(action="report", period="month")
    if re.fullmatch(r"(?:а\s+)?теперь\s+(?:сделай\s+)?по всем(?: камерам)?[.!?]?", q):
        return Plan(action="report", reference="rescope_report", all_cameras=True)
    if len(ordinals) == 1 and re.fullmatch(
        r"(?:(?:а\s+)?теперь\s+|нет[,\s]+)?(?:снова\s+)?только по \S+(?: камер[еы])?[.!?]?", q
    ):
        return Plan(action="report", reference="rescope_report", ordinal=ordinal)
    if re.fullmatch(r"(?:стоп[,\s]+)?не отправляй[.!?]?", q):
        return Plan(action="stop_sharing")
    if re.fullmatch(r"(?:отправь|скинь) (?:эту )?карточку (?:в )?(?:telegram|телеграм|телегу)[.!?]?", q):
        return Plan(action="share_card", reference="event")
    if re.fullmatch(r"(?:открой|покажи|запусти) (?:сетку |все )?(?:потоки|трансляции)(?: (?:открытых|подключ[её]нных) камер)?[.!?]?", q):
        return Plan(action="navigate", section="streams", all_cameras=True)
    if re.fullmatch(r"открой (?:все разреш[её]нные камеры|подключ[её]нную камеру)[.!?]?", q):
        return Plan(action="navigate", section="streams", all_cameras="все" in q)
    if re.fullmatch(r"(?:дай|выдай|создай|покажи) qr(?:[- ]код)? (?:для )?(?:(?:новой )?камеры|подключения(?: телефона)?)[.!?]?", q):
        return Plan(action="navigate", section="phone_pairing")
    if re.fullmatch(r"(?:найди|найти) (?:автомобиль|машину) по номеру[.!?]?", q):
        return Plan(action="navigate", section="vehicle_search")
    plate = re.fullmatch(r"(?:найди|найти) (?:автомобиль|машину) по номеру\s+([0-9a-zа-яё -]{2,20})[.!?]?", q)
    if plate and any(char.isdigit() for char in plate[1]):
        return Plan(action="navigate", section="vehicle_search", plate_query=plate[1].upper())
    if ordinal and re.fullmatch(r"удали \S+ камер[уы][.!?]?", q):
        return Plan(action="navigate", section="delete_camera", ordinal=ordinal)
    inactive = re.fullmatch(r"(?:удали|подготовь удаление) все (неактивные|неработающие|не работающие|отключ[её]нные) камеры[.!?]?", q)
    if inactive:
        state = "disabled" if inactive[1].startswith("отключ") else "offline"
        return Plan(action="navigate", section="delete_camera", all_cameras=True, camera_state=state)
    if re.fullmatch(r"(?:а )?теперь за (?:вчера|сегодня)[.!?]?", q):
        return Plan(action="violations", reference="reperiod_search", period="yesterday" if "вчера" in q else "today")
    delete_camera = re.fullmatch(r"(?:удали|подготовь удаление) камер[уы](?:\s+((?:cam|phone)-[a-z0-9_-]{1,58}|\d{1,12}))?[.!?]?", q)
    if delete_camera:
        return Plan(action="navigate", section="delete_camera", camera_query=delete_camera[1])
    camera_settings = re.fullmatch(r"(?:отключи|выключи|переименуй) (?:\S+ )?камер[уы](?:\s+((?:cam|phone)-[a-z0-9_-]{1,58}|\d{1,12}))?[.!?]?", q)
    if camera_settings:
        return Plan(action="navigate", section="camera_settings", camera_query=camera_settings[1], ordinal=ordinal)
    if ordinal and re.fullmatch(r"(?:отправь|скинь) \S+(?: (?:отч[её]т|pdf))?[.!?]?", q):
        return Plan(action="share_report", reference="document", ordinal=ordinal)
    if (ordinal and re.fullmatch(r"(?:открой|покажи) \S+ (?:отч[её]т|pdf)[.!?]?", q)
        or re.fullmatch(r"(?:покажи,? что (?:туда|в отч[её]т) вошло|(?:кого|что) ты включил в pdf)[.!?]?", q)):
        return Plan(action="inspect_report", ordinal=ordinal)
    telegram_report = False
    if re.search(r"отправ|подготов|скинь", q) and re.search(r"telegram|телеграм|телег[уа]", q):
        if not re.search(r"отч[её]т|вс[её]|или|№\s*\d+.*№", q):
            if card_match:
                return Plan(action="card", event_id=int(card_match[1]))
            number_word = re.search(r"\bномер\s+(один|два|три|четыре|пять)\b", q)
            if number_word and "карточк" in q:
                values = {"один": 1, "два": 2, "три": 3, "четыре": 4, "пять": 5}
                return Plan(action="card", event_id=values[number_word[1]])
            if "карточк" in q and camera_ref:
                return Plan(action="card", reference="event")
        if re.fullmatch(r"(?:отправь|скинь) (?:его|этот файл|этот документ) (?:в )?(?:telegram|телеграм|телегу)[.!?]?", q):
            return Plan(action="share_report", reference="document")
        if re.search(r"отч[её]т|отправк|pdf", q) and not re.search(r"сегодня|вчера|\bза\b|камер|\d", q):
            if not re.search(r"недел|час", q):
                return Plan(action="share_report", reference="report")
        telegram_report = bool(re.search(r"\bнарушен|\bpdf\b|отч[её]т", q)) and not re.search(r"карточк|или|сбо[ийя]|отключени|обрыв|просто[ийя]", q)
    # Local commands with unsupported filters must not silently broaden a PDF.
    if (re.search(r"удали|подтверди\b|отклони\b|по номеру|штрафуй|исправь|\bshell\b|\bcmd\b|секрет|токен|поставь лимит", q)
            or not telegram_report and re.search(r"отправ|telegram|телеграм", q)):
        return Plan(action="help")
    wants_zones = re.search(r"настро|измен|поменя|редактор|задать|выбрать|где|поставь", q) and re.search(
        r"ж[её]лт.{0,4} лини|(?:границ|редактор).*зон|(?:порог|задержк|секунд).*зон", q)
    if not wants_zones and re.search(r"настро|куда зайти|поменять|где", q) and re.search(r"стоян|порог|фиксац", q):
        return Plan(action="navigate", section="timing")
    if re.search(r"добав(ить|ь) (?:новую )?камер", q):
        return Plan(action="navigate", section="add_camera")
    wants_map = re.search(r"\bкарт[ауеы]\b|\bгде\s+(?:стоят|расположены|находятся)\s+(?:камеры|точки наблюдения)\b", q)
    wants_map = wants_map and not re.search(r"нарушен|отч[её]т|pdf", q)
    if re.search(r"^открой (?:журнал )?нарушения[.!]?$", q):
        return Plan(action="navigate", section="violations")
    if re.search(r"^открой отч[её]ты[.!]?$", q):
        return Plan(action="navigate", section="reports")
    if card_match and not re.search(r"камер", q):
        return Plan(action="card", event_id=int(card_match[1]))
    if re.search(r"последн[её]е (?:нарушение|зафиксированное событие)", q):
        return Plan(action="card")
    if re.search(r"сколько.*стоял|почему.*наруш", q):
        return Plan(action="card", reference="event")

    period = "all"
    for pattern, value in ((r"\b(?:эту неделю|этой неделе|текущую неделю|текущей неделе)\b", "calendar_week"),
                           (r"\b(?:прошлую неделю|прошлой неделе)\b", "previous_week"),
                           (r"\b(?:прошлый месяц|прошлом месяце)\b", "previous_month"),
                           (r"\b(?:этот месяц|этом месяце|текущий месяц)\b", "calendar_month"),
                           (r"\bза\s+(?:последний\s+)?месяц\b", "month"),
                           (r"сегодня|бүгін", "today"), (r"вчера", "yesterday"),
                           (r"недел", "week"), (r"последний час", "hour")):
        if re.search(pattern, q):
            period = value
            break
    camera_token = r"(?:(?:cam|phone)-[a-z0-9_-]+|[0-9]{1,12})(?![\w-])"
    requested = {(match[0], match.span()) for match in
                 re.finditer(r"(?<![\w-])(?:cam|phone)-[a-z0-9_-]+(?![\w-])", q)}
    for match in re.finditer(
        rf"\bкамер(?:ами|ам|ах|ой|[уыае])\s+((?:№\s*)?{camera_token}(?:\s*(?:[,;/&]|\bи\b)\s*(?:№\s*)?{camera_token})*)", q
    ):
        requested.update((item[0], (match.start(1) + item.start(), match.start(1) + item.end()))
                         for item in re.finditer(camera_token, match[1]))
    camera_queries = list(dict.fromkeys(item for item, _ in sorted(requested, key=lambda pair: pair[1])))
    if (all_cameras or camera_queries) and re.search(r"\b(?:кроме|исключая|или|except)\b", q):
        return Plan(action="help")
    if (all_cameras and camera_queries) or len(camera_queries) > MAX_CAMERA_SELECTION or any(len(item) > 64 for item in camera_queries):
        return Plan(action="help")
    camera = None if requested or all_cameras else re.search(
        r"\bкамер[уе]\s+([^.!?]{1,64}?)(?=\s+(?:за|вчера|сегодня)\b|[.!?]|$)", q)
    camera_query = camera[1].strip() if camera else camera_queries[0] if len(camera_queries) == 1 else None
    remainder = q
    spans = {span for _, span in requested}
    if camera:
        spans.add(camera.span())
    for start, end in sorted(spans, reverse=True):
        remainder = remainder[:start] + " " * (end - start) + remainder[end:]
    selection = {"camera_query": camera_query, "camera_queries": camera_queries if len(camera_queries) > 1 else [],
                 "all_cameras": all_cameras}
    selected = bool(camera_query or camera_queries or all_cameras)
    if wants_zones:
        return Plan(action="navigate", section="zones", **selection)
    if (re.search(r"\d|(?:cam|phone)-|позавчера|\bгод\b|\bс\s+\S+\s+по\b", remainder)
            or "месяц" in remainder and period not in ("month", "calendar_month", "previous_month")):
        return Plan(action="help") if telegram_report or selected else None
    if period == "all" and re.search(r"\bза\s+\S", remainder):
        return Plan(action="help") if telegram_report else None
    confirmed_only = bool(re.search(r"подтвержд[её]н", q))
    statuses = {"зафиксирован": "fixed", "обнаружен": "detected", "на проверке": "review",
                "устран[её]н": "cured", "отклон[её]н": "dismissed"}
    status = next((value for pattern, value in statuses.items() if re.search(pattern, q)), "")
    parking_report = (not re.search(r"нарушен", q) and re.search(r"статистик|отч[её]т|\bpdf\b", q)
                      and re.search(r"парков|стоянок", q))
    if selected and re.search(r"^(?:открой|покажи)\s+(?:поток|видео|трансляцию)\b", q):
        return Plan(action="navigate", section="streams", **selection)
    if wants_map:
        return Plan(action="navigate", section="map", **selection,
                    reference=camera_ref if not selected else None, ordinal=ordinal)
    if telegram_report:
        if parking_report:
            return Plan(action="help")
        if period == "all" and not selected and not camera_ref:
            return Plan(action="help")
        return Plan(action="share_report", period=period, **selection,
                    reference=camera_ref if not selected else None, ordinal=ordinal,
                    event_status=status, confirmed_only=confirmed_only)
    if parking_report:
        return Plan(action="parking_report", period="today" if period == "all" and not selected else period,
                    **selection, reference=camera_ref if not selected else None, ordinal=ordinal)
    if re.search(r"\bpdf\b|отч[её]т|сводк", q):
        multiple = ordinals if not selected and len(ordinals) > 1 else []
        if period == "all" and not selected and not camera_ref:
            if re.search(r"\b(?:по ним|из них|по этим (?:событиям|нарушениям))\b", q):
                return Plan(action="report", reference="search")
            if re.fullmatch(r"(?:сделай|подготовь|скачай) pdf[.!?]?", q):
                return Plan(action="report", reference="search")
            return None
        return Plan(action="incident_report" if re.search(ISSUE_TERM, q) else "report",
                    period=period, **selection, reference=camera_ref if not selected and not multiple else None,
                    ordinal=ordinal, camera_ordinals=multiple,
                    event_status=status, confirmed_only=confirmed_only)
    if re.search(r"нарушен|бұзушылық|событи[яй] на проверке|что было вчера", q):
        return Plan(action="violations", period=period, **selection,
                    reference=camera_ref if not selected else None, ordinal=ordinal,
                    event_status=status, confirmed_only=confirmed_only)
    if re.search(ISSUE_TERM, q) and not selected and not camera_ref:
        return Plan(action="navigate", section="incidents")
    if camera_query or camera_queries:
        state = "offline" if re.search(r"офлайн|offline|не работают", q) else "all"
        return Plan(action="cameras", **selection, camera_detail=camera_detail, camera_state=state)
    if re.search(r"\b(?:ai|ии)\b|аналитик", q) and re.search(r"почему|не видит|не анализ|работ", q):
        return Plan(action="cameras", reference="camera")
    if not selected and re.search(r"камер.*(?:чаще всего|больше всего).*(?:не работа|отключ|сбо)", q):
        return Plan(action="fleet", camera_detail="outage_rank", period="week" if period == "all" else period)
    if camera_ref and re.search(r"покажи|открой|работ|отключ|сбой|последн|что с|почему|когда", q) and not re.search(r"сколько.*стоял", q):
        return Plan(action="cameras", reference=camera_ref, ordinal=ordinal, camera_detail=camera_detail)
    if re.search(r"офлайн|offline|отключ[её]н|не работ|отвалил", q):
        return Plan(action="fleet", camera_state="offline")
    if ("camera status" in q or re.search(CAMERA_TERM, q)
            and re.search(r"нормальн|в порядке|(?:что|ч[её]) там|что у нас|есть проблемы|провер[ьи]|сколько|\bбар ма\b", q)):
        return Plan(action="fleet", phones_only="телефон" in q, all_cameras=all_cameras)
    if re.fullmatch(r"(?:покажи |открой )?(?:все )?камеры[.!?]?", q):
        return Plan(action="navigate", section="cameras", all_cameras=all_cameras)
    if all_cameras:
        return Plan(action="fleet", all_cameras=True)
    return None


def local_steps(question):
    parts = re.split(r"[.!?]\s+(?:и\s+)?|(?:,\s*|\s+и\s+)(?=(?:сделай|подготовь|покажи|сформируй)\b)", question, flags=re.IGNORECASE)
    if len(parts) > 3:
        return []
    plans = [local_plan(part) for part in parts]
    return [plan or Plan(action="help") for plan in plans] if any(plans) else []


class ProviderUnavailable(Exception):
    pass


class ProviderLimit(Exception):
    pass


def provider_config():
    key = os.getenv("OPENAI_API_KEY", "").strip()
    model = os.getenv("ULYTAU_ASSISTANT_OPENAI_MODEL", "").strip()
    if os.getenv("ULYTAU_ASSISTANT_OPENAI_ENABLED") == "1" and key and model:
        return key, model
    return None


def local_model_config():
    model = os.getenv("ULYTAU_ASSISTANT_LOCAL_MODEL", "").strip()
    if not model:
        return None
    port = os.getenv("ULYTAU_ASSISTANT_LOCAL_PORT", "18089")
    if not port.isascii() or not port.isdecimal() or len(port) > 5 or not 1 <= int(port) <= 65535:
        raise ProviderUnavailable
    key_path = os.getenv("ULYTAU_ASSISTANT_LOCAL_KEY_FILE", "").strip()
    key = ""
    if key_path:
        try:
            with Path(key_path).open(encoding="utf-8") as source:
                key = source.read(513).strip()
        except (OSError, ValueError):
            raise ProviderUnavailable from None
        if not re.fullmatch(r"[A-Za-z0-9_-]{24,512}", key):
            raise ProviderUnavailable
    return model, f"http://127.0.0.1:{int(port)}/v1/chat/completions", key


_calls = deque()
_lock = threading.Lock()


def reserve_call(account: str):
    now = time.monotonic()
    with _lock:
        while _calls and _calls[0][0] <= now - 86400:
            _calls.popleft()
        recent = [actor for ts, actor in _calls if ts > now - 60]
        if len(_calls) >= 100 or len(recent) >= 12 or recent.count(account) >= 4:
            raise ProviderLimit
        _calls.append((now, account))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


INSTRUCTIONS = (
    "Interpret operator requests in Russian, Kazakh or English. Call plan_actions with one to three steps. "
    "Use fleet for an overview or offline cameras, camera_detail outage_rank for ranking by number of outages, "
    "cameras for device details, incident_report for outage PDF, "
    "parking_report for parking PDF (if unspecified, use today), report for violations. "
    "Use reference camera/event/search/report/document for a prior entity. Ordinal means the camera's position in the shown list. "
    "Preserve each named camera in camera_queries for a list, or set all_cameras for an explicit all-camera request. "
    "Use search for output derived from the last search (e.g. 'PDF по ним'), document for sharing the last PDF. "
    "Use share_report with reference report only to present a confirmation for the prepared report. "
    "Ask for clarification via help if filters or references are uncertain. Use help for secret access and edits. "
    "For deleting a camera, only open its existing confirmation UI when the requested camera is identifiable. "
    "For sharing a single card, use card; it only opens preparation. "
    "Navigate streams for live video, phone_pairing for enrollment, zones for drawing zones, timing for thresholds, "
    "vehicle_search for a number plate (plate_query, when supplied), camera_settings for metadata and availability, "
    "and delete_camera only to review the target in authorized UI. Never suggest a URL. "
    "Use reperiod_search when the user only changes the period of the latest violation search. "
    "Use card without event_id or reference only for the latest fixed incident. Reports need a period or camera. "
    "'fixed' is a video analytics status. Use confirmed_only for human-confirmed or resolved violations. "
    "Week means seven local calendar days including today."
)

INSTRUCTIONS_VERSION = "2026-12-03.3"


def role_context(role):
    capabilities = {
        "admin": "Can open camera management, zone and threshold editors, QR enrollment and document review.",
        "operator": "Can view streams, map and journals, create QR invitations and prepare confirmed document exports. No camera administration.",
        "inspector": "Can view authorized cameras, journals and reports. No camera administration, enrollment or external sending.",
    }
    return " Server role: " + capabilities.get(role, "Read-only; privileged actions require server authorization.")


_local_generation = threading.BoundedSemaphore()
LOCAL_MODEL_PROMPT = (
    "Ты определяешь действия помощника Yellow Line Guard. Ответ строго в JSON: "
    '{"steps":[{"action":"..."}]}. Не отвечай текстом и не выдумывай данные. '
    "Действия: fleet — сводка по камерам (camera_state offline для пропавших); "
    "cameras — конкретная камера (camera_query — её имя, адрес или номер); "
    "violations — поиск нарушений; card — карточка (event_id — целый номер); "
    "report — PDF нарушений; incident_report — PDF сбоев; parking_report — PDF парковок; "
    "navigate — раздел (section: map, cameras, streams, phone_pairing, zones, violations, incidents, reports, timing, add_camera, camera_settings, vehicle_search); "
    "help — непонятный запрос или просьба изменить, удалить, раскрыть секреты. "
    "Для периода ставь period today (сегодня), yesterday (вчера), week (семь дней) или hour (час). "
    "Для предыдущей камеры ставь reference camera; если указана позиция в списке, ordinal — целое число. "
    "Для PDF по найденным нарушениям ставь action report и reference search. Для последнего PDF используй reference document при share_report. "
    "Номер явно указанной камеры передавай строкой в camera_query. "
    "Для нескольких камер передай каждый ID в camera_queries; для всех камер явно ставь all_cameras true. "
    'Примеры: «У нас картинка где-то пропала?» → {"steps":[{"action":"fleet","camera_state":"offline"}]}; '
    '«Где расположены камеры?» → {"steps":[{"action":"navigate","section":"map"}]}; '
    '«Что было с жёлтой линией вчера?» → {"steps":[{"action":"violations","period":"yesterday"}]}. '
    "Если нужно открыть или показать живое видео, используй navigate/streams, а не сводку fleet. "
    '«Камералардың тікелей көрсетілімін ашшы» → {"steps":[{"action":"navigate","section":"streams","all_cameras":true}]}; '
    '«Камералардың жағдайы қалай?» → {"steps":[{"action":"fleet"}]}. '
    "Можно выбрать не больше трёх действий. Если сомневаешься, выбери help."
)


def local_model_plan(question: str, context: Context, role=None) -> list[Plan]:
    config = local_model_config()
    if config is None:
        raise ProviderUnavailable
    if not _local_generation.acquire(blocking=False):
        raise ProviderLimit
    try:
        model, url, key = config
        hints = (f" Камер в последнем списке: {len(context.cameras)}. Камера выбрана: {bool(context.camera)}. "
                 f"Есть результат поиска: {context.search is not None}. Есть PDF: {context.document is not None}.")
        payload = {
            "model": model, "temperature": 0, "max_tokens": 320, "stream": False,
            "messages": [{"role": "system", "content": LOCAL_MODEL_PROMPT + role_context(role) + hints},
                         {"role": "user", "content": question}],
            "response_format": {"type": "json_schema", "schema": Steps.model_json_schema()},
        }
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        request = Request(url, data=json.dumps(payload).encode(), headers=headers)
        with build_opener(NoRedirect(), ProxyHandler({})).open(request, timeout=40) as response:
            result = json.loads(response.read(65537))
        choice, = result["choices"]
        if choice["finish_reason"] != "stop":
            raise ProviderUnavailable
        return Steps.model_validate_json(choice["message"]["content"]).steps
    except (OSError, ValueError, KeyError, TypeError):
        raise ProviderUnavailable from None
    finally:
        _local_generation.release()


def provider_plan(question: str, account: str, context: Context | None = None, role=None) -> list[Plan]:
    settings = provider_config()
    if settings is None:
        raise ProviderUnavailable
    key, model = settings
    reserve_call(account)
    model = cloud_model_for(question, model)
    schema = Steps.model_json_schema()
    for definition in (schema, *schema.get("$defs", {}).values()):
        definition["required"] = list(definition["properties"])
        for field in definition["properties"].values():
            field.pop("default", None)
    context = context or Context()
    hints = {"camera_choices": len(context.cameras), "camera_focused": context.camera is not None,
             "event_focused": context.event is not None, "report_available": context.report is not None,
             "search_available": context.search is not None, "document_available": context.document is not None}
    payload = {
        "model": model, "store": False, "max_output_tokens": 650,
        "instructions": INSTRUCTIONS + role_context(role), "input": question,
        "tools": [{"type": "function", "name": "plan_actions", "strict": True, "parameters": schema,
                   "description": "Choose safe application tools. Local context availability: " + json.dumps(hints)}],
        "tool_choice": {"type": "function", "name": "plan_actions"}, "parallel_tool_calls": False,
    }
    request = Request("https://api.openai.com/v1/responses", data=json.dumps(payload).encode(),
                      headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    try:
        with build_opener(NoRedirect()).open(request, timeout=8) as response:
            result = json.loads(response.read(65537))
        if result["status"] != "completed":
            raise ProviderUnavailable
        outputs = [item for item in result["output"] if item["type"] == "function_call"]
        if len(outputs) != 1 or outputs[0]["name"] != "plan_actions":
            raise ProviderUnavailable
        return Steps.model_validate_json(outputs[0]["arguments"]).steps
    except (OSError, ValueError, KeyError, TypeError):
        raise ProviderUnavailable from None


def cloud_model_for(question, default):
    if len(question) >= 100 or re.search(r"\b(?:и|and)\b", question, flags=re.IGNORECASE):
        return os.getenv("ULYTAU_ASSISTANT_OPENAI_COMPLEX_MODEL", "").strip() or default
    return default


def model_label(mode, question):
    if mode == "openai":
        return cloud_model_for(question, os.getenv("ULYTAU_ASSISTANT_OPENAI_MODEL", "").strip())[:128]
    if mode == "local_model":
        return os.getenv("ULYTAU_ASSISTANT_LOCAL_MODEL", "").strip()[:128]
    return "builtin"
