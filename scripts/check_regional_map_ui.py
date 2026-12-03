"""Regional map acceptance against a disposable real API and Chromium.

All cameras, health rows, credentials and frames are synthetic. No worker,
monitor, model or notification dispatcher starts. External browser requests,
including map tiles, are blocked before transport by default. --live-tiles
also checks the current synthetic viewport against OSM. This is not a measurement
of real camera uptime, map-provider availability, CV accuracy or delivery.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import socket
import sqlite3
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

from PIL import Image, ImageDraw
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
TOTAL = 44
LOCATED = 42


def run(chromium: str | None = None, screenshots: Path | None = None,
        preflight_only: bool = False, live_tiles: bool = False) -> None:
    checks: list[str] = []
    with tempfile.TemporaryDirectory(prefix="ulytau-regional-map-") as directory:
        work = Path(directory)
        frames, runtime = work / "frames", work / "runtime"
        (frames / "previews").mkdir(parents=True)
        runtime.mkdir()
        cfg_path, db_path = work / "settings.json", work / "test.sqlite3"
        config = json.loads((ROOT / "backend/tests/fixtures/synthetic_settings.json").read_text(encoding="utf-8"))
        config["zones"] = []
        config["notifications"] = {"telegram_enabled": False, "gmail_enabled": False,
            "whatsapp_enabled": False, "email_enabled": False,
            "recipients": {"telegram": [], "gmail": [], "whatsapp": []},
            "whatsapp": {"template_name": "", "language": "ru"}}
        config["monitoring"] = {"enabled": True, "stale_after_sec": 30,
            "failure_after_sec": 15, "startup_grace_sec": 180, "recovery_after_sec": 10}
        private_source = "rtsp://synthetic-user:map-private-test-only@127.0.0.1:1/no-camera"
        config["cameras"] = []
        for index in range(TOTAL):
            config["cameras"].append({"id": f"MAP-{index:02d}",
                "address": f"Synthetic map location {index:02d}", "role": "yellow_line",
                "fps_process": 5, "enabled": True, "monitoring_enabled": True,
                "maintenance": False, "latitude": 46.2 + (index % 7) * .42 if index < LOCATED else None,
                "longitude": 64.0 + (index // 7) * 1.1 if index < LOCATED else None})
        config["cameras"][0]["stream_url"] = private_source
        config["cameras"][31].update(latitude=config["cameras"][0]["latitude"],
                                     longitude=config["cameras"][0]["longitude"])
        config["cameras"][2].update(latitude=43.238, longitude=76.945,
                                     address="Synthetic outside-region location")
        config["cameras"][5]["address"] = '<img src=x onerror="window.mapInjected=1">'
        cfg_path.write_text(json.dumps(config), encoding="utf-8")
        picture = Image.new("RGB", (480, 270), (25, 45, 65))
        drawing = ImageDraw.Draw(picture)
        drawing.rectangle((50, 90, 420, 200), fill=(170, 190, 200))
        drawing.text((30, 30), "SYNTHETIC FRAME / UI TEST ONLY", fill=(255, 220, 100))
        picture.save(frames / "previews" / (hashlib.sha256(b"MAP-00").hexdigest() + ".jpg"), "JPEG")
        env = dict(os.environ, ULYTAU_ENV="production", ULYTAU_CONFIG=str(cfg_path),
            ULYTAU_DB=str(db_path), ULYTAU_RUNTIME=str(runtime), ULYTAU_FRAMES=str(frames),
            ULYTAU_SECRET="synthetic-regional-map-secret-never-for-deployment",
            ULYTAU_ADMIN_PW="synthetic-regional-admin-password",
            ULYTAU_OPERATOR_PW="synthetic-regional-operator-password",
            ULYTAU_INSPECTOR_PW="synthetic-regional-inspector-password",
            TELEGRAM_BOT_TOKEN="", TELEGRAM_CHAT_ID="", SMTP_PASSWORD="",
            GMAIL_USERNAME="", GMAIL_APP_PASSWORD="", WHATSAPP_ACCESS_TOKEN="",
            WHATSAPP_PHONE_NUMBER_ID="", WHATSAPP_API_VERSION="")
        with socket.socket() as available:
            available.bind(("127.0.0.1", 0))
            port = available.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"

        def api(path, token=None, payload=None, method=None, raw=False):
            headers = {"Content-Type": "application/json"}
            if token:
                headers["Authorization"] = "Bearer " + token
            request = urllib.request.Request(origin + path, headers=headers, method=method,
                data=json.dumps(payload).encode() if payload is not None else None)
            with urllib.request.urlopen(request, timeout=20) as response:
                return response.read() if raw else json.load(response)

        def refresh_health():
            # Explicit test fixture timestamps; no monitor/camera worker runs.
            stamp = time.time()
            status = {"camera_id": "MAP-00", "state": "running", "source_kind": "live",
                "updated_at": stamp, "frames": 10, "detector_ready": True, "ocr_ready": True,
                "error_code": None, "last_frame_received_at": stamp, "capture_state": "running",
                "frame_age_seconds": .1, "dropped_frames": 0, "max_frame_age_seconds": 2.0}
            (runtime / (hashlib.sha256(b"MAP-00").hexdigest() + ".json")).write_text(
                json.dumps(status), encoding="utf-8")
            with closing(sqlite3.connect(db_path)) as db, db:
                db.execute("UPDATE service_heartbeats SET updated_t=?", (stamp,))
                db.execute("UPDATE camera_health SET updated_t=?", (stamp,))

        with tempfile.TemporaryFile(mode="w+b") as log:
            server = subprocess.Popen([sys.executable, "-m", "uvicorn", "backend.app.main:app",
                "--host", "127.0.0.1", "--port", str(port)], cwd=ROOT, env=env,
                stdout=log, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == 'nt' else 0)
            try:
                for _ in range(100):
                    try:
                        api("/api/health")
                        break
                    except OSError:
                        if server.poll() is not None:
                            raise RuntimeError("Synthetic regional map API exited before readiness")
                        time.sleep(.1)
                else:
                    raise RuntimeError("Synthetic regional map API did not start")
                tokens = {role: api("/api/login", payload={"username": role,
                    "password": env[f"ULYTAU_{role.upper()}_PW"]})["token"]
                    for role in ("operator", "inspector", "admin")}
                api("/api/cameras", tokens["operator"])
                stamp = time.time()
                with closing(sqlite3.connect(db_path)) as db, db:
                    db.execute("INSERT INTO service_heartbeats(name,updated_t,state) VALUES(?,?,?)",
                               ("monitor", stamp, "running"))
                    db.execute("INSERT INTO camera_health(camera_id,first_seen_t,state,last_healthy_t,reason,updated_t) VALUES(?,?,?,?,?,?)",
                               ("MAP-00", stamp - 900, "healthy", stamp, "", stamp))
                    db.execute("INSERT INTO camera_health(camera_id,first_seen_t,state,last_healthy_t,unhealthy_since,reason,updated_t) VALUES(?,?,?,?,?,?,?)",
                               ("MAP-31", stamp - 900, "offline", stamp - 301, stamp - 300, "stream_interrupted", stamp))
                    db.execute("INSERT INTO camera_incidents(id,camera_id,address,started_t,detected_t,reason) VALUES(1,?,?,?,?,?)",
                               ("MAP-31", "Synthetic map location 31", stamp-300, stamp-285, "stream_interrupted"))
                    db.execute("UPDATE camera_health SET incident_id=1 WHERE camera_id='MAP-31'")
                refresh_health()
                try:
                    api("/api/map/cameras")
                    raise AssertionError("Anonymous map access was allowed")
                except urllib.error.HTTPError as error:
                    assert error.code == 401
                for role, token in tokens.items():
                    inventory = api("/api/map/cameras", token)
                    assert inventory["total"] == TOTAL and len(inventory["items"]) == TOTAL
                    by_id = {item["id"]: item for item in inventory["items"]}
                    assert by_id["MAP-31"]["health"]["state"] == "offline"
                    assert by_id["MAP-00"]["health"]["state"] == "healthy"
                    assert by_id["MAP-01"]["health"]["state"] == "unknown"
                    assert by_id["MAP-02"]["latitude"] == 43.238
                    assert by_id["MAP-43"]["latitude"] is None
                    public = json.dumps(inventory)
                    assert "map-private-test-only" not in public and "rtsp://" not in public
                    assert "source_env" not in public and "stream_url" not in public
                    frame = api("/api/cameras/MAP-00/frame", token, raw=True)
                    assert frame.startswith(b"\xff\xd8") and len(frame) > 1000
                assert len(api("/api/cameras?limit=20", tokens["operator"])["items"]) == 20
                outline = api("/app/maps/ulytau-region.geojson")
                assert outline["properties"]["source"].endswith("/14312737")
                assert outline["properties"]["licence"] == "ODbL-1.0"
                assert outline["bbox"] == [62.9500893, 45.9996097, 72.1225863, 49.9381768]
                checks.append("real_api_all_three_roles_full_inventory_independent_of_page_no_secrets_and_real_jpeg_format")
                checks.append("bundled_real_regional_outline_source_license_and_extent")
                if preflight_only:
                    print(json.dumps({"result": "api_preflight_passed", "checks": checks,
                        "browser_executed": False, "external_requests_sent": False}, indent=2))
                    return

                with sync_playwright() as playwright:
                    launch = {"headless": True}
                    if chromium:
                        launch["executable_path"] = chromium
                    browser = playwright.chromium.launch(**launch)
                    if live_tiles:
                        tile_page = browser.new_page(viewport={"width": 1280, "height": 950})
                        tile_url = "https://tile.openstreetmap.org/"
                        replies, failures = [], []
                        tile_page.on("response", lambda response: replies.append(response.status)
                                     if response.url.startswith(tile_url) else None)
                        tile_page.on("requestfailed", lambda request: failures.append(request.failure)
                                     if request.url.startswith(tile_url) else None)
                        tile_page.goto(origin + "/")
                        tile_page.locator("#username").fill("operator")
                        tile_page.locator("#password").fill(env["ULYTAU_OPERATOR_PW"])
                        tile_page.locator("#loginButton").click()
                        tile_page.locator("#tab-map").click()
                        with tile_page.expect_request(lambda req: req.url.startswith(tile_url)) as first_tile:
                            tile_page.locator("#mapTiles").check()
                        try:
                            expect(tile_page.locator("#mapStatus")).to_contain_text("OpenStreetMap включена", timeout=15000)
                        finally:
                            print(json.dumps({"osm_responses": replies, "osm_failures": failures,
                                "osm_referer_matches_app_origin": first_tile.value.all_headers().get("referer") == origin + "/"}))
                        assert first_tile.value.all_headers().get("referer") == origin + "/"
                        checks.append("real_osm_viewport_tiles_decoded_with_origin_referer")
                        if screenshots:
                            screenshots.mkdir(parents=True, exist_ok=True)
                            tile_page.wait_for_function("""() => [...document.querySelectorAll('#fleetMap img.leaflet-tile-loaded')]
                                .every(image => Number(getComputedStyle(image).opacity) === 1)""", timeout=5000)
                            tile_page.locator("#regionalMapHost").screenshot(path=screenshots / "regional-map-live-osm.png")
                        tile_page.context.close()
                    context = browser.new_context(viewport={"width": 1440, "height": 1080},
                                                  timezone_id="Asia/Qyzylorda")
                    blocked_external: list[str] = []

                    def local_only(route):
                        if route.request.url.startswith(origin + "/"):
                            route.continue_()
                        else:
                            blocked_external.append(route.request.url)
                            route.abort()

                    context.route("**/*", local_only)
                    page = context.new_page()
                    errors: list[str] = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.goto(origin + "/")

                    def login(role):
                        refresh_health()
                        page.locator("#username").fill(role)
                        page.locator("#password").fill(env[f"ULYTAU_{role.upper()}_PW"])
                        page.locator("#loginButton").click()
                        expect(page.locator("#dashboard")).to_be_visible()
                        page.locator("#tab-map").click()
                        expect(page.locator("#fleetMap")).to_be_visible()
                        expect(page.locator("#mapCount")).to_contain_text(f"Всего: {TOTAL}")
                        expect(page.locator("#camerasRefresh")).to_be_enabled()

                    def snap(name):
                        if screenshots:
                            screenshots.mkdir(parents=True, exist_ok=True)
                            page.screenshot(path=str(screenshots / name), full_page=True)

                    def frame_visible():
                        page.locator('#mapCameraList [data-map-camera="MAP-00"]').get_by_role("button", name="Кадр", exact=True).click()
                        expect(page.locator("#fleetDialog")).to_be_visible()
                        expect(page.locator("#fleetDialogBody img")).to_be_visible()
                        assert page.locator("#fleetDialogBody img").evaluate("img => img.naturalWidth") == 480
                        page.locator("#closeFleetDialog").click()

                    login("operator")
                    page.locator("#tab-cameras").click()
                    expect(page.locator("#fleetCameraList [data-camera-id]")).to_have_count(20)
                    page.locator("#tab-map").click()
                    page.wait_for_function("""count => {
                        const singles = document.querySelectorAll('#fleetMap [data-map-marker]').length;
                        const grouped = [...document.querySelectorAll('#fleetMap [data-cluster-size]')];
                        return singles + grouped.reduce((sum, marker) => sum + Number(marker.dataset.clusterSize), 0) === count;
                    }""", arg=LOCATED)
                    healthy_pin = page.locator('#fleetMap [data-map-marker="MAP-00"] .rm-map-marker')
                    offline_pin = page.locator('#fleetMap [data-map-marker="MAP-31"] .rm-map-marker')
                    expect(healthy_pin).to_have_css("background-color", "rgb(37, 131, 103)")
                    expect(offline_pin).to_have_css("background-color", "rgb(220, 89, 99)")
                    assert abs(healthy_pin.bounding_box()["x"] - offline_pin.bounding_box()["x"]) >= 30
                    healthy_pin.click()
                    expect(page.locator(".leaflet-popup-content")).to_contain_text("MAP-00")
                    page.locator(".leaflet-popup-close-button").click()
                    offline_pin.click()
                    expect(page.locator(".leaflet-popup-content")).to_contain_text("MAP-31")
                    page.locator(".leaflet-popup-close-button").click()
                    page.locator("#mapQuery").fill("MAP")
                    page.locator("#mapQuery").fill("")
                    checks.append("coincident_offline_and_healthy_cameras_remain_individually_selectable")
                    expect(page.locator("#mapCreate")).to_be_hidden()
                    expect(page.locator("[data-map-edit]")).to_have_count(0)
                    expect(page.locator('#mapCameraList [data-map-camera="MAP-05"]')).to_contain_text("<img src=x")
                    assert page.evaluate("window.mapInjected === undefined")
                    assert not blocked_external
                    frame_visible()
                    page.locator("#tab-cameras").click()
                    page.locator('#cameraPager [data-page="next"]').click()
                    expect(page.locator("#fleetCameraList [data-camera-id]")).to_have_count(20)
                    expect(page.locator('#fleetCameraList [data-camera-id="MAP-31"]')).to_have_count(1)
                    page.wait_for_function("""count => {
                        const singles = document.querySelectorAll('#fleetMap [data-map-marker]').length;
                        const grouped = [...document.querySelectorAll('#fleetMap [data-cluster-size]')];
                        return singles + grouped.reduce((sum, marker) => sum + Number(marker.dataset.clusterSize), 0) === count;
                    }""", arg=LOCATED)
                    page.locator("#tab-cameras").click()
                    page.locator("#cameraQuery").fill("MAP-00")
                    page.locator("#camerasFilter button[type=submit]").click()
                    expect(page.locator("#fleetCameraList [data-camera-id]")).to_have_count(1)
                    page.locator("#tab-map").click()
                    page.wait_for_function("""count => {
                        const singles = document.querySelectorAll('#fleetMap [data-map-marker]').length;
                        const grouped = [...document.querySelectorAll('#fleetMap [data-cluster-size]')];
                        return singles + grouped.reduce((sum, marker) => sum + Number(marker.dataset.clusterSize), 0) === count;
                    }""", arg=LOCATED)
                    checks.append("operator_all_42_cameras_represented_across_paging_and_filtering_address_safe")
                    page.locator("#tab-map").click()
                    page.locator("#mapQuery").fill("MAP-31")
                    expect(page.locator("#fleetMap [data-map-marker]")).to_have_count(1)
                    expect(page.locator('#mapCameraList [data-map-camera="MAP-31"]')).to_contain_text("Видео не подтверждено")
                    page.locator("#mapHealth").select_option("healthy")
                    expect(page.locator("#fleetMap [data-map-marker]")).to_have_count(0)
                    expect(page.locator("#mapEmpty")).to_be_visible()
                    page.locator("#mapQuery").fill("")
                    page.locator("#mapHealth").select_option("offline")
                    page.locator("#mapQuery").fill("MAP-31")
                    expect(page.locator("#fleetMap [data-map-marker]")).to_have_count(1)
                    expect(page.locator('#fleetMap [data-map-marker="MAP-31"] [data-health="offline"], #fleetMap [data-cluster-size] [data-health="offline"]')).to_have_count(1)
                    page.locator("#mapQuery").fill("")
                    page.locator("#mapHealth").select_option("unlocated")
                    expect(page.locator("#mapCameraList [data-map-camera]")).to_have_count(2)
                    expect(page.locator("#fleetMap [data-map-marker]")).to_have_count(0)
                    expect(page.locator("#mapEmpty")).to_contain_text("нет координат")
                    page.locator("#mapHealth").select_option("all")
                    page.wait_for_function("""count => {
                        const singles = document.querySelectorAll('#fleetMap [data-map-marker]').length;
                        const grouped = [...document.querySelectorAll('#fleetMap [data-cluster-size]')];
                        return singles + grouped.reduce((sum, marker) => sum + Number(marker.dataset.clusterSize), 0) === count;
                    }""", arg=LOCATED)
                    page.locator("#mapQuery").fill("MAP-00")
                    single = page.locator('#fleetMap [data-map-marker="MAP-00"]')
                    expect(single.locator(".rm-map-marker")).to_have_css("background-color", "rgb(37, 131, 103)")
                    single.focus()
                    page.keyboard.press("Enter")
                    expect(page.locator(".leaflet-popup-content")).to_contain_text("MAP-00")
                    page.locator("#mapQuery").fill("")
                    page.locator(".leaflet-popup-close-button").click()
                    page.locator("#mapRegion").click()
                    snap("regional-map-all-network.png")
                    checks.append("separate_map_filters_unlocated_list_exact_status_colors_keyboard_popup")

                    def fail_map(route):
                        route.fulfill(status=503, content_type="application/json",
                                      body=json.dumps({"detail": "Synthetic map inventory unavailable"}))

                    context.route("**/api/map/cameras", fail_map)
                    page.locator("#camerasRefresh").click()
                    expect(page.locator("#regionalMapError")).to_be_visible()
                    expect(page.locator('#fleetMap [data-health="healthy"]')).to_have_count(0)
                    expect(page.locator('#fleetMap [data-health="offline"]').first).to_be_visible()
                    expect(page.locator('#fleetMap [data-health]:not([data-health="offline"])')).to_have_count(0)
                    expect(page.locator("#mapStatus")).to_contain_text("Данные устарели")
                    expect(page.locator("#mapStatus")).to_contain_text("Получены")
                    expect(page.locator("#mapStatus")).to_contain_text("последние координаты")
                    context.unroute("**/api/map/cameras", fail_map)
                    refresh_health()
                    page.locator("#camerasRefresh").click()
                    expect(page.locator("#regionalMapError")).to_be_hidden()
                    expect(page.locator('#fleetMap [data-health="offline"]').first).to_be_visible()
                    page.locator("#mapTiles").check()
                    expect(page.locator("#mapStatus")).to_contain_text("недоступна")
                    assert blocked_external and all(url.startswith("https://tile.openstreetmap.org/") for url in blocked_external)
                    assert all("MAP-" not in url and "Synthetic" not in url and "private" not in url for url in blocked_external)
                    assert page.locator("#fleetMap img.leaflet-tile").first.evaluate("img => img.referrerPolicy") == "origin"
                    page.wait_for_function("""count => {
                        const singles = document.querySelectorAll('#fleetMap [data-map-marker]').length;
                        const grouped = [...document.querySelectorAll('#fleetMap [data-cluster-size]')];
                        return singles + grouped.reduce((sum, marker) => sum + Number(marker.dataset.clusterSize), 0) === count;
                    }""", arg=LOCATED)
                    with BytesIO() as tile:
                        Image.new("RGB", (256, 256), (190, 215, 190)).save(tile, "PNG")
                        test_tile = tile.getvalue()
                    context.route("https://tile.openstreetmap.org/**", lambda route:
                                  route.fulfill(content_type="image/png", body=test_tile))
                    page.evaluate("window.dispatchEvent(new Event('online'))")
                    expect(page.locator("#mapStatus")).to_contain_text("OpenStreetMap включена")
                    page.locator("#mapTiles").uncheck()
                    checks.append("map_api_failure_grays_stale_health_and_tiles_recover_in_a_new_viewport")
                    initial = origin + "/#/camera-incidents/1"
                    page.locator("#logoutButton").click()
                    page.goto(initial)
                    page.locator("#username").fill("operator")
                    page.locator("#password").fill(env["ULYTAU_OPERATOR_PW"])
                    page.locator("#loginButton").click()
                    expect(page.locator("#fleetDialogBody")).to_contain_text("MAP-31")
                    expect(page.locator("#fleetDialogBody")).to_contain_text("Прерван видеопоток")
                    page.get_by_role("button", name="Отметить прочитанным").click()
                    expect(page.locator("#fleetDialogBody")).to_contain_text("Вы отметили прочтение")
                    snap("incident-offline-and-read.png")
                    page.locator("#closeFleetDialog").click()
                    assert api("/api/camera-incidents/1", tokens["operator"])["closed_t"] is None
                    assert api("/api/camera-incidents/1", tokens["inspector"])["acknowledged_t"] is None
                    page.locator('#incidentUnreadOnly').check()
                    page.locator('#incidentsFilter button[type=submit]').click()
                    expect(page.locator('#incidentUnreadSummary')).to_contain_text(': 0')
                    expect(page.locator('#incidentList [data-incident-id="1"]')).to_have_count(0)
                    page.locator('#incidentUnreadOnly').uncheck()
                    page.locator('#incidentsFilter button[type=submit]').click()
                    for _ in range(2):
                        page.locator("#camerasRefresh").click()
                        expect(page.locator('#incidentList [data-incident-id="1"]')).to_have_count(1)
                        expect(page.locator("#camerasRefresh")).to_be_enabled()
                    with closing(sqlite3.connect(db_path)) as db, db:
                        db.execute("UPDATE camera_health SET state='unknown',reason='worker_stale' WHERE camera_id='MAP-31'")
                    refresh_health()
                    page.locator("#tab-map").click()
                    page.locator("#camerasRefresh").click()
                    page.locator("#mapQuery").fill("MAP-31")
                    page.locator("#mapFit").click()
                    expect(page.locator('#fleetMap [data-map-marker="MAP-31"] [data-health="offline"]')).to_be_visible()
                    page.locator("#mapQuery").fill("")
                    with closing(sqlite3.connect(db_path)) as db, db:
                        stamp = time.time()
                        db.execute("UPDATE camera_health SET state='healthy',incident_id=NULL,reason='',updated_t=? WHERE camera_id='MAP-31'", (stamp,))
                        db.execute("UPDATE camera_incidents SET recovered_t=?,closed_t=?,close_reason='recovered' WHERE id=1", (stamp-10,stamp))
                    refresh_health()
                    page.locator("#camerasRefresh").click()
                    expect(page.locator('#incidentList [data-incident-id="1"]')).to_contain_text("Поток восстановлен")
                    expect(page.locator('#incidentList [data-incident-id="1"]')).to_have_count(1)
                    snap("incident-recovered.png")
                    checks.append("map_incident_login_focus_read_receipt_dedup_and_recovery_history")


                    page.locator("#tab-map").click()
                    page.set_viewport_size({"width": 390, "height": 844})
                    page.locator("#regionalMapHost").scroll_into_view_if_needed()
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
                    snap("regional-map-mobile.png")
                    page.set_viewport_size({"width": 1440, "height": 1080})
                    page.locator("#logoutButton").click()
                    login("inspector")
                    page.locator("#tab-map").click()
                    expect(page.locator("#mapCreate")).to_be_hidden()
                    expect(page.locator("[data-map-edit]")).to_have_count(0)
                    frame_visible()
                    page.locator("#logoutButton").click()
                    login("admin")
                    page.locator("#tab-map").click()
                    frame_visible()
                    expect(page.locator("#mapCreate")).to_be_enabled()
                    expect(page.locator("[data-map-edit]").first).to_be_visible()
                    checks.append("all_three_roles_view_camera_frames_and_map_mobile_layout_no_overflow")

                    page.locator("#mapCreate").click()
                    expect(page.locator("#mapPickHint")).to_be_visible()
                    page.keyboard.press("Escape")
                    expect(page.locator("#mapPickHint")).to_be_hidden()
                    assert api("/api/map/cameras", tokens["admin"])["total"] == TOTAL
                    page.locator("#mapCreate").click()
                    # An empty map location, clear of controls/markers. Choosing only
                    # prefills an editor; it must not create an installed camera.
                    page.locator("#fleetMap").click(position={"x": 150, "y": 300})
                    expect(page.locator("#cameraEditor")).to_be_visible()
                    latitude = float(page.locator("#cameraEditLatitude").input_value())
                    longitude = float(page.locator("#cameraEditLongitude").input_value())
                    assert -90 <= latitude <= 90 and -180 <= longitude <= 180
                    assert api("/api/map/cameras", tokens["admin"])["total"] == TOTAL
                    page.locator("#cameraEditId").fill("MAP-NEW")
                    page.locator("#cameraEditAddress").fill("Synthetic added from map; no connected camera")
                    page.locator("#cameraMetadataForm button[type=submit]").click()
                    expect(page.locator("#cameraEditResult")).to_contain_text("сохранена")
                    saved = next(c for c in api("/api/map/cameras", tokens["admin"])["items"] if c["id"] == "MAP-NEW")
                    assert saved["latitude"] == latitude and saved["longitude"] == longitude
                    page.locator('[data-camera-editor-pane="source"]').click()
                    expect(page.locator("#cameraSourceMode")).to_have_value("direct")
                    synthetic_url = "rtsp://map-test:never-display-map-test@127.0.0.1:1/no-camera"
                    page.locator("#cameraSourceUrl").fill(synthetic_url)
                    page.locator("#cameraSourceMode").select_option("environment")
                    expect(page.locator("#cameraSourceUrl")).to_have_value("")
                    page.locator("#cameraSourceMode").select_option("direct")
                    page.locator("#cameraSourceUrl").fill(synthetic_url)
                    page.locator("#saveCameraSource").click()
                    expect(page.locator("#cameraSourceResult")).to_contain_text("подключение сохранено")
                    expect(page.locator("#cameraSourceUrl")).to_have_value("")
                    stored = json.loads(cfg_path.read_text(encoding="utf-8"))
                    assert next(c for c in stored["cameras"] if c["id"] == "MAP-NEW")["stream_url"] == synthetic_url
                    for path in ("/api/map/cameras", "/api/settings", "/api/admin/camera-sources"):
                        assert "never-display-map-test" not in json.dumps(api(path, tokens["admin"]))
                    assert "never-display-map-test" not in page.content()
                    page.locator('[data-camera-editor-pane="overview"]').click()
                    page.locator("#deleteCamera").click()
                    expect(page.locator("#confirmDeleteCamera")).to_be_visible()
                    page.locator("#closeFleetDialog").click()
                    assert api("/api/map/cameras", tokens["admin"])["total"] == TOTAL + 1
                    page.locator("#deleteCamera").click()
                    page.locator("#confirmDeleteCamera").click()
                    expect(page.locator("#fleetDialog")).to_be_hidden()
                    expect(page.locator("#fleetUpdated")).to_contain_text("MAP-NEW удалена")
                    assert api("/api/map/cameras", tokens["admin"])["total"] == TOTAL
                    page.locator("#tab-map").click()
                    expect(page.locator("#mapCount")).to_contain_text(f"Всего: {TOTAL}")
                    expect(page.locator('#fleetMap [data-map-marker="MAP-NEW"]')).to_have_count(0)
                    snap("regional-map-admin.png")
                    with closing(sqlite3.connect(db_path)) as db, db:
                        db.execute("INSERT INTO violations(id,plate,plate_valid,conf,gate,status,camera_id,"
                                   "zone,address,detected_t,hour,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                                   (42, '', 0, 0.2, 'reject', 'dismissed', 'MAP-31', 'Test zone', '',
                                    time.time(), 0, time.time()))
                        db.execute('INSERT INTO audit_log(actor, action, source_table, source_id, note, created_t) '
                                   'VALUES(?,?,?,?,?,?)', ('operator', 'dismiss', 'violations', 42, 'Проверено', time.time()))
                    page.locator('#tab-settings').click()
                    page.locator('#settingsSystem').click()
                    expect(page.locator('#auditRows')).to_contain_text('Проверено')
                    page.locator('#auditRows').get_by_role('button', name='Нарушение №42').click()
                    expect(page.locator('#recordBody')).to_contain_text('MAP-31')
                    page.locator('#closeCardButton').click()
                    page.locator('#logoutButton').click()
                    expect(page.locator('#auditRows tr')).to_have_count(0)
                    checks.append('admin_audit_reads_actual_entries_and_clears_on_logout')
                    assert not errors, errors
                    checks.append("admin_pick_cancel_prefill_without_write_save_write_only_rtsp_delete_cancel_and_confirm")
                    browser.close()
            except Exception:
                log.flush()
                log.seek(0)
                print(log.read().decode("utf-8", errors="replace"), file=sys.stderr)
                raise
            finally:
                if server.poll() is None:
                    if os.name == "nt":
                        server.send_signal(signal.CTRL_BREAK_EVENT)
                    else:
                        server.terminate()
                try:
                    server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait(timeout=5)
    print(json.dumps({"checks": checks, "passed": len(checks), "real_osm_tiles_requested": live_tiles,
        "fixture": "synthetic cameras and health; no CV or notifications"}, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chromium", help="Optional real Chromium executable")
    parser.add_argument("--screenshots", type=Path)
    parser.add_argument("--preflight-only", action="store_true", help="Verify API fixture only; does not claim browser checks")
    parser.add_argument("--live-tiles", action="store_true", help="Also load visible OSM tiles in the synthetic browser fixture")
    arguments = parser.parse_args()
    run(arguments.chromium, arguments.screenshots, arguments.preflight_only, arguments.live_tiles)
