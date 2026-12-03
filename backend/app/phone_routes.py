"""Phone pairing, QR generation and same-origin WebRTC signaling."""
from base64 import b64encode
from io import BytesIO
import time

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from starlette.concurrency import run_in_threadpool

from . import config, db, evidence, phone_media, phone_pairing, runtime


class InviteInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)


class ClaimInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: SecretStr


class LocationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)


def _call(function, *args):
    try:
        return function(*args)
    except phone_media.MediaError as error:
        raise HTTPException(error.status, str(error)) from None


def build_router(require_user, require_operator):
    router = APIRouter(prefix="/api/phone-cameras")

    @router.get("")
    def inventory(user=Depends(require_user)):
        enabled = _call(phone_media.settings) is not None
        return {"enabled": enabled, "items": phone_media.inventory(user) if enabled else []}

    @router.post("/invitations", status_code=201)
    def invite(payload: InviteInput, user=Depends(require_operator)):
        import qrcode

        if user.get("role") not in ("operator", "admin"):
            raise HTTPException(403)
        settings = _call(phone_media.require_settings)
        invitation = _call(phone_media.create_invite, user["sub"], payload.name.strip())
        url = f"{settings.public_url}/app/phone.html?v=3#{invitation.token}"
        image = BytesIO()
        qrcode.make(url, box_size=5, border=4).save(image, format="PNG")
        return {"camera_id": invitation.camera_id, "url": url, "expires_t": invitation.expires_t,
                "qr": "data:image/png;base64," + b64encode(image.getvalue()).decode("ascii")}

    @router.post("/claim")
    def claim(payload: ClaimInput):
        _call(phone_media.require_settings)
        result = phone_pairing.claim(payload.token.get_secret_value())
        if result is None or not phone_media.camera_available(result.camera_id):
            raise HTTPException(404, "Приглашение недействительно, использовано или истекло")
        return {"camera_id": result.camera_id, "token": result.token}

    def publisher(camera_id: str, authorization: str = Header(default="")):
        if not authorization.startswith("Bearer ") or not phone_pairing.authorized(camera_id, authorization[7:]):
            raise HTTPException(401, "Требуется действующее подключение телефона")
        return camera_id

    def available(camera_id):
        _call(phone_media.require_settings)
        if not phone_media.camera_available(camera_id):
            raise HTTPException(404, "Камера недоступна")

    @router.get("/{camera_id}/location", status_code=204)
    def location_supported(camera_id: str, owner=Depends(publisher)):
        available(camera_id)
        return Response(status_code=204)

    @router.put("/{camera_id}/location")
    def set_location(camera_id: str, payload: LocationInput, owner=Depends(publisher)):
        available(camera_id)

        def change(raw):
            camera = next((item for item in raw.get("cameras", []) if item["id"] == owner and item.get("phone")), None)
            if not camera or not camera.get("enabled", True) or camera.get("maintenance", False):
                raise HTTPException(404, "Камера недоступна")
            camera.update(latitude=round(payload.latitude, 6), longitude=round(payload.longitude, 6))
            if "phone_location_shared" not in camera:
                camera["monitoring_enabled"] = True  # Preserve first-share behavior for legacy enrollment.
            camera["phone_location_shared"] = True
            return {"ok": True, "monitoring_enabled": camera.get("monitoring_enabled", False)}

        _, revision = config.raw_settings_snapshot()
        try:
            result, _ = config.mutate_raw_settings(change, revision)
        except config.SettingsConflict:
            raise HTTPException(409, "Настройки камеры изменились. Повторите передачу геопозиции.") from None
        return result

    @router.get("/{camera_id}/diagnostics")
    def diagnostics(camera_id: str, user=Depends(require_user)):
        available(camera_id)
        now = time.time()
        raw = config.raw_settings()
        camera = next((item for item in raw.get("cameras", []) if item["id"] == camera_id), None)
        if camera is None or camera.get("phone") is not True:
            raise HTTPException(404, "Камера недоступна")
        worker = runtime.read_statuses(now=now, camera_ids=[camera_id], include_revision=True)[camera_id]
        summary = runtime.phone_status(camera, raw, worker, now)
        worker.pop("camera_revision", None)
        return {**worker, **summary, "sampled_at": now}

    @router.get("/{camera_id}/analysis-frame")
    def analysis_frame(camera_id: str, user=Depends(require_user)):
        worker = diagnostics(camera_id, user)
        if worker["analysis_state"] != "active" or worker["stream_observed_since"] is None:
            raise HTTPException(404, "Свежий кадр анализа ещё не получен")
        try:
            data, captured = evidence.read_jpeg_snapshot(str(runtime.snapshot_path(camera_id, annotated=True)))
        except (OSError, ValueError, RuntimeError, TypeError, SyntaxError, Warning):
            raise HTTPException(404, "Свежий кадр анализа ещё не получен") from None
        if captured < worker["stream_observed_since"] or not -1 <= time.time() - captured <= 10:
            raise HTTPException(404, "Свежий кадр анализа ещё не получен")
        return Response(data, media_type="image/jpeg", headers={
            "Cache-Control": "private, no-store", "X-Frame-Timestamp": str(captured),
        })

    def ice(camera_id, kind):
        available(camera_id)
        links = _call(phone_media.options, camera_id, kind)
        return Response(status_code=204, headers={"Link": links} if links else {})

    async def offer(camera_id, kind, owner, request):
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/sdp":
            raise HTTPException(415, "Ожидается предложение SDP")
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > phone_media.MAX_SDP:
                raise HTTPException(413, "Слишком большое предложение SDP")
            data.extend(chunk)
        if not data.startswith(b"v=0") or b"\nm=audio " in data:
            raise HTTPException(422, "Допускается только видеосессия без звука")
        session, answer = await run_in_threadpool(_call, phone_media.begin, camera_id, kind, owner, bytes(data))
        return Response(answer, status_code=201, media_type="application/sdp",
                        headers={"Location": f"/api/phone-cameras/{camera_id}/{kind}/{session}"})

    def stop(camera_id, kind, session, owner):
        if not _call(phone_media.end, camera_id, session, owner, kind):
            raise HTTPException(404, "Видеосессия не найдена")
        return Response(status_code=204)

    def heartbeat(camera_id, kind, session, owner):
        if not phone_media.touch(camera_id, session, owner, kind):
            raise HTTPException(404, "Видеосессия завершилась")
        return Response(status_code=204)

    @router.options("/{camera_id}/whip")
    def options_publish(camera_id: str, owner=Depends(publisher)):
        return ice(camera_id, "whip")

    @router.options("/{camera_id}/whep")
    def options_view(camera_id: str, user=Depends(require_user)):
        return ice(camera_id, "whep")

    @router.post("/{camera_id}/whip")
    async def publish(camera_id: str, request: Request, owner=Depends(publisher)):
        return await offer(camera_id, "whip", owner, request)

    @router.post("/{camera_id}/whep")
    async def view(camera_id: str, request: Request, user=Depends(require_user)):
        return await offer(camera_id, "whep", user["sub"], request)

    @router.delete("/{camera_id}/whip/{session}")
    def stop_publish(camera_id: str, session: str, owner=Depends(publisher)):
        return stop(camera_id, "whip", session, owner)

    @router.delete("/{camera_id}/whep/{session}")
    def stop_view(camera_id: str, session: str, user=Depends(require_user)):
        return stop(camera_id, "whep", session, user["sub"])

    @router.put("/{camera_id}/whip/{session}")
    def ping_publish(camera_id: str, session: str, owner=Depends(publisher)):
        return heartbeat(camera_id, "whip", session, owner)

    @router.put("/{camera_id}/whep/{session}")
    def ping_view(camera_id: str, session: str, user=Depends(require_user)):
        return heartbeat(camera_id, "whep", session, user["sub"])

    @router.delete("/{camera_id}/connection", status_code=204)
    def disconnect(camera_id: str, user=Depends(require_operator)):
        _call(phone_media.require_settings)
        row = db.conn().execute("SELECT issued_by FROM phone_pairings WHERE camera_id=?", (camera_id,)).fetchone()
        if row is None or (user["role"] != "admin" and row["issued_by"] != user["sub"]):
            raise HTTPException(404, "Камера не найдена")
        _call(phone_media.disconnect, camera_id)
        return Response(status_code=204)

    return router
