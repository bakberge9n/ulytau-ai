"""Fleet browser acceptance with synthetic evidence and an isolated real API.

Starts no camera, monitor, model or notification dispatcher. All credentials and
recipients are synthetic, and browser requests outside the temporary
origin are blocked (including explicitly enabled map tiles). This verifies UI/API
integration, not CV accuracy, real camera uptime or external message delivery.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import signal
import subprocess
import sys
import tempfile
import time
from urllib.parse import parse_qs, urlsplit
import urllib.error
import urllib.request

import cv2
import numpy as np
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def run(chromium: str | None = None, screenshots: Path | None = None, preflight_only: bool = False) -> None:
    checks: list[str] = []
    with tempfile.TemporaryDirectory(prefix="ulytau-fleet-ui-") as directory:
        work = Path(directory)
        frames, runtime = work / "frames", work / "runtime"
        frames.mkdir()
        runtime.mkdir()
        cfg_path, db_path = work / "settings.json", work / "test.sqlite3"
        config = json.loads((ROOT / "backend/tests/fixtures/synthetic_settings.json").read_text(encoding="utf-8"))
        private_source = "rtsp://synthetic-user:never-show-private@127.0.0.1:1/no-camera"
        config["notifications"] = {"telegram_enabled": False, "gmail_enabled": False,
                                   "whatsapp_enabled": False, "email_enabled": False,
                                   "recipients": {"telegram": [], "gmail": [], "whatsapp": []},
                                   "whatsapp": {"template_name": "", "language": "ru"}}
        config["monitoring"] = {"enabled": True, "stale_after_sec": 30,
                                "failure_after_sec": 15, "startup_grace_sec": 180,
                                "recovery_after_sec": 10}
        config["cameras"] = [
            {"id": "CAM-01", "address": "Synthetic camera one", "role": "yellow_line", "fps_process": 5,
             "enabled": True, "monitoring_enabled": True, "maintenance": False,
             "latitude": 47.90, "longitude": 67.53, "stream_url": private_source},
            {"id": "CAM-02", "address": "Synthetic camera two — test-only failure", "role": "yellow_line", "fps_process": 5,
             "enabled": True, "monitoring_enabled": True, "maintenance": False,
             "latitude": None, "longitude": None},
            {"id": "CAM-03", "address": "Synthetic completed file", "role": "yellow_line", "fps_process": 5,
             "enabled": True, "monitoring_enabled": False, "maintenance": False,
             "latitude": None, "longitude": None},
            {"id": "CAM-04", "address": '<img src=x onerror="window.fleetInjected=1">', "role": "parking", "fps_process": 5,
             "enabled": True, "monitoring_enabled": False, "maintenance": False,
             "latitude": None, "longitude": None},
        ]
        for index in range(5, 28):
            config["cameras"].append({"id": f"CAM-{index:02d}", "address": f"Synthetic camera {index}",
                                      "role": "yellow_line", "fps_process": 5, "enabled": True,
                                      "monitoring_enabled": False, "maintenance": False,
                                      "latitude": None, "longitude": None})
        config["zones"] = [{"id": "z-01", "name": "Synthetic zone one", "kind": "forbidden", "camera_id": "CAM-01",
                            "polygon": [[.1, .1], [.9, .1], [.9, .9]]},
                           {"id": "z-02", "name": "Synthetic zone two", "kind": "forbidden", "camera_id": "CAM-02",
                            "polygon": [[.1, .1], [.9, .1], [.9, .9]]}]
        cfg_path.write_text(json.dumps(config), encoding="utf-8")
        env = dict(os.environ, ULYTAU_ENV="production", ULYTAU_CONFIG=str(cfg_path), ULYTAU_DB=str(db_path),
                   ULYTAU_FRAMES=str(frames), ULYTAU_RUNTIME=str(runtime),
                   ULYTAU_SECRET="synthetic-fleet-browser-secret-not-for-deployment",
                   ULYTAU_OPERATOR_PW="synthetic-fleet-operator-password",
                   ULYTAU_INSPECTOR_PW="synthetic-fleet-inspector-password",
                   ULYTAU_ADMIN_PW="synthetic-fleet-admin-password",
                   TELEGRAM_BOT_TOKEN="synthetic-telegram", TELEGRAM_CHAT_ID="", SMTP_PASSWORD="",
                   GMAIL_USERNAME="synthetic-sender@example.invalid", GMAIL_APP_PASSWORD="synthetic-gmail",
                   WHATSAPP_ACCESS_TOKEN="synthetic-whatsapp", WHATSAPP_PHONE_NUMBER_ID="100000000000000",
                   WHATSAPP_API_VERSION="v27.0", ULYTAU_PUBLIC_URL="",
                   CAMERA_FIXTURE_SOURCE=private_source)
        evidence: dict[int, tuple[Path, Path]] = {}
        for event_id in [1, 2, *range(10, 30), 50, 51]:
            pair = []
            for phase in ["detected", "fixed"]:
                frame = np.full((120, 240, 3), (30 + event_id, 40, 60 if phase == "fixed" else 20), dtype=np.uint8)
                cv2.putText(frame, f"SYNTHETIC {event_id} {phase}", (4, 60), cv2.FONT_HERSHEY_SIMPLEX, .4, (255, 255, 255), 1)
                target = frames / f"synthetic-{event_id}-{phase}.jpg"
                assert cv2.imwrite(str(target), frame)
                pair.append(target)
            evidence[event_id] = tuple(pair)
        # Required failure case is a real rejected truncated file, never accepted evidence.
        evidence[51][1].write_bytes(b"\xff\xd8\xff")
        now = time.time()
        for camera_id, worker_state, source_kind in [("CAM-01", "running", "live"), ("CAM-03", "completed", "file")]:
            status = {"camera_id": camera_id, "state": worker_state, "source_kind": source_kind, "updated_at": now,
                      "frames": 10, "detector_ready": True, "ocr_ready": True, "error_code": None,
                      "last_frame_received_at": now, "capture_state": "running", "frame_age_seconds": .1,
                      "dropped_frames": 0, "max_frame_age_seconds": 2.0}
            (runtime / (hashlib.sha256(camera_id.encode()).hexdigest() + ".json")).write_text(json.dumps(status), encoding="utf-8")
        with socket.socket() as available:
            available.bind(("127.0.0.1", 0))
            port = available.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"

        def api(path: str, token: str | None = None, payload: dict | None = None, method: str | None = None):
            headers = {"Content-Type": "application/json"}
            if token:
                headers["Authorization"] = "Bearer " + token
            request = urllib.request.Request(origin + path, headers=headers,
                                             data=json.dumps(payload).encode() if payload is not None else None,
                                             method=method)
            with urllib.request.urlopen(request, timeout=20) as response:
                return json.load(response)

        with (work / "server.log").open("w+") as log:
            server = subprocess.Popen([sys.executable, "-m", "uvicorn", "backend.app.main:app",
                                       "--host", "127.0.0.1", "--port", str(port)],
                                      cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == 'nt' else 0)
            try:
                for _ in range(100):
                    try:
                        api("/api/health")
                        break
                    except OSError:
                        if server.poll() is not None:
                            raise RuntimeError("Synthetic fleet API exited before readiness")
                        time.sleep(.1)
                else:
                    raise RuntimeError("Synthetic fleet API did not start")
                admin = api("/api/login", payload={"username": "admin", "password": env["ULYTAU_ADMIN_PW"]})["token"]
                inspector = api("/api/login", payload={"username": "inspector", "password": env["ULYTAU_INSPECTOR_PW"]})["token"]
                operator = api("/api/login", payload={"username": "operator", "password": env["ULYTAU_OPERATOR_PW"]})["token"]
                api("/api/violations", admin)  # Real migrations, including the human review schema.
                with closing(sqlite3.connect(db_path)) as db, db:
                    for event_id, pair in evidence.items():
                        plate = "123 ABC 01" if event_id in (1, 2) else "789 XYZ 01" if event_id == 50 else "987 XYZ 01" if event_id == 51 else f"{200 + event_id} ABC 01"
                        camera_id = "CAM-02" if event_id == 2 else "CAM-01"
                        address = "Synthetic camera two — test-only failure" if event_id == 2 else "Synthetic camera one"
                        db.execute("INSERT INTO violations(id,plate,plate_valid,conf,gate,status,camera_id,zone,address,"
                                   "detected_t,fixed_t,shot_detect,shot_fix,hour,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   (event_id, plate, 1, .9, "auto", "fixed", camera_id, "Synthetic zone", address,
                                    now - 600, now - 420, str(pair[0]), str(pair[1]), 12, now - 420))
                    db.execute("INSERT INTO camera_incidents(id,camera_id,address,started_t,detected_t,last_healthy_t,reason) VALUES(?,?,?,?,?,?,?)",
                               (1, "CAM-02", "Synthetic camera two — test-only failure", now - 300, now - 285, now - 301, "worker_not_started"))
                    db.execute("INSERT INTO camera_incidents(id,camera_id,address,started_t,detected_t,reason,recovered_t,closed_t,close_reason) VALUES(?,?,?,?,?,?,?,?,?)",
                               (2, "CAM-02", "Synthetic recovered incident", 100, 115, "worker_not_started", 200, 200, "recovered"))
                    db.execute("INSERT INTO camera_health(camera_id,first_seen_t,state,last_healthy_t,unhealthy_since,incident_id,reason,updated_t) VALUES(?,?,?,?,?,?,?,?)",
                               ("CAM-02", now - 900, "offline", now - 301, now - 300, 1, "worker_not_started", now))
                    db.execute("INSERT INTO camera_health(camera_id,first_seen_t,state,last_healthy_t,reason,updated_t) VALUES(?,?,?,?,?,?)",
                               ("CAM-01", now - 900, "healthy", now, "", now))
                    db.execute("INSERT INTO service_heartbeats(name,updated_t,state) VALUES(?,?,?)", ("monitor", now, "running"))
                    db.execute("INSERT INTO service_heartbeats(name,updated_t,state,detail) VALUES(?,?,?,?)", ("fleet", now, "error", "capacity_exceeded"))
                    db.execute("INSERT INTO service_heartbeats(name,updated_t,state) VALUES(?,?,?)", ("notifier", now, "stopped"))
                    db.execute("INSERT INTO notification_jobs(id,source_table,source_id,channel,status,attempts,text,"
                               "next_attempt_t,created_t,updated_t,last_error) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                               (1, "camera_incidents", 1, "telegram", "pending", 0, "Synthetic browser fixture: never dispatch", now, now, now, ""))
                for event_id in [1, 2, *range(10, 30)]:
                    record = api(f"/api/violations/{event_id}", inspector)
                    api(f"/api/violations/{event_id}/review", inspector,
                        {"action": "confirm", "plate": record["plate"], "note": "Synthetic evidence approved for UI test only", "expected_version": 0})
                board = api("/api/cases?q=123", inspector)
                assert len(board["items"]) == 1 and board["items"][0]["event_count"] == 2
                try:
                    api("/api/violations/50/review", operator, {"action": "confirm", "plate": "789 XYZ 01", "note": "Must be forbidden", "expected_version": 0})
                    raise AssertionError("Operator unexpectedly permitted to confirm")
                except urllib.error.HTTPError as error:
                    assert error.code == 403
                checks.append("real_api_setup_unique_plate_keeps_two_camera_events_and_role_guard")
                first_page = api("/api/cases?limit=20", inspector)
                second_page = api("/api/cases?limit=20&after=" + first_page["next_after"], inspector)
                assert len(first_page["items"]) == 20 and len(second_page["items"]) == 1
                assert len({item["plate_key"] for item in first_page["items"] + second_page["items"]}) == 21
                filtered_detail = api("/api/cases/123ABC01?camera_id=CAM-01", inspector)
                assert filtered_detail["total_events"] == 1 and filtered_detail["events"][0]["camera_id"] == "CAM-01"
                routes = api("/api/admin/notifications", admin)
                assert all(channel["credentials_present"] and not channel["configuration_complete"]
                           for channel in routes["readiness"].values())
                assert "synthetic-gmail" not in json.dumps(routes) and "synthetic-whatsapp" not in json.dumps(routes)
                sources = api("/api/admin/camera-sources", admin)
                assert sources["items"][0]["kind"] == "private" and "never-show-private" not in json.dumps(sources)
                assert "never-show-private" not in json.dumps(api("/api/settings", operator))
                assert api("/api/camera-incidents/1", operator)["notifications"][0]["status"] == "pending"
                checks.append("api_cursor_paging_filtered_details_private_sources_and_readiness")

                def refresh_synthetic_health():
                    # Fixed fixture timestamps are refreshed explicitly; no monitor process runs.
                    stamp = time.time()
                    with closing(sqlite3.connect(db_path)) as db, db:
                        db.execute("UPDATE service_heartbeats SET updated_t=?", (stamp,))
                        db.execute("UPDATE camera_health SET updated_t=?", (stamp,))
                    for camera_id in ("CAM-01", "CAM-03"):
                        path = runtime / (hashlib.sha256(camera_id.encode()).hexdigest() + ".json")
                        worker = json.loads(path.read_text(encoding="utf-8"))
                        worker["updated_at"] = stamp
                        worker["last_frame_received_at"] = stamp
                        path.write_text(json.dumps(worker), encoding="utf-8")

                refresh_synthetic_health()
                inventory = api("/api/cameras?limit=20", operator)
                assert inventory["total"] == 27 and len(inventory["items"]) == 20
                assert set(inventory["services"]) == {"monitor", "fleet", "notifier"}
                healthy = next(camera for camera in inventory["items"] if camera["id"] == "CAM-01")
                assert healthy["health"]["reason"] == "" and healthy["health"]["reason_text"] == ""
                offline = api("/api/cameras?state=offline", operator)
                assert [camera["id"] for camera in offline["items"]] == ["CAM-02"]
                assert offline["items"][0]["health"]["reason_text"] == "Обработчик не запущен"
                assert api("/api/camera-incidents/1", operator)["reason_text"] == "Обработчик не запущен"
                checks.append("api_camera_inventory_paging_and_persisted_incident_state")
                if preflight_only:
                    print(json.dumps({"result": "api_preflight_passed", "checks": checks,
                                      "browser_executed": False, "external_notifications_sent": False}, ensure_ascii=False, indent=2))
                    return

                with sync_playwright() as playwright:
                    launch = {"headless": True}
                    if chromium:
                        launch["executable_path"] = chromium
                    browser = playwright.chromium.launch(**launch)
                    context = browser.new_context(viewport={"width": 1440, "height": 1100}, timezone_id="Asia/Qyzylorda")
                    external_requests: list[str] = []

                    def allow_local_only(route):
                        if route.request.url.startswith(origin + "/"):
                            route.continue_()
                        else:
                            external_requests.append(route.request.url)
                            route.abort()

                    context.route("**/*", allow_local_only)
                    page = context.new_page()
                    errors: list[str] = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.goto(origin + "/")

                    def login(role: str):
                        page.locator("#username").fill(role)
                        page.locator("#password").fill(env[f"ULYTAU_{role.upper()}_PW"])
                        page.locator("#loginButton").click()
                        expect(page.locator("#dashboard")).to_be_visible()
                        expect(page.locator("#roleSummary")).not_to_be_empty()

                    def current_case(query: str):
                        page.locator("#tab-cases").click()
                        page.locator("#caseMode").select_option("current")
                        page.locator("#caseQuery").fill(query)
                        page.locator("#casesFilter button[type=submit]").click()
                        # Activation and mode selection also load the board. Wait for
                        # the latest applied query, not an intermediate matching card.
                        expect(page.locator("#casesRefresh")).to_be_enabled()
                        expect(page.locator("#fleetError")).to_be_hidden()

                    def open_event(event_id: int):
                        # This is the same supported deep link that notification cards use.
                        page.evaluate("id => { window.location.hash = '#/violations/' + id; }", event_id)
                        expect(page.locator("#recordDialog")).to_be_visible()
                        expect(page.locator("#recordTitle")).to_contain_text(f"№{event_id}")
                        expect(page.locator("#humanReviewSummary")).to_be_visible()

                    def snap(name: str):
                        if screenshots:
                            screenshots.mkdir(parents=True, exist_ok=True)
                            page.evaluate("""async () => {
                                await document.fonts.ready;
                                window.scrollTo(0, 0);
                                await new Promise(requestAnimationFrame);
                                await new Promise(requestAnimationFrame);
                            }""")

                            def layout():
                                return page.evaluate("""() => {
                                    const main = document.querySelector('main.shell');
                                    const footer = main.querySelector('footer.footer');
                                    return {
                                        viewport_height: innerHeight, viewport_width: innerWidth,
                                        scroll_y: scrollY, device_scale: devicePixelRatio,
                                        document_height: document.documentElement.scrollHeight,
                                        body_height: document.body.scrollHeight,
                                        main_bottom: main.getBoundingClientRect().bottom + scrollY,
                                        footer_bottom: footer.getBoundingClientRect().bottom + scrollY,
                                        main_padding_bottom: parseFloat(getComputedStyle(main).paddingBottom),
                                        ready_cards: document.querySelectorAll('#caseList [data-plate-key]').length,
                                        attention_cards: document.querySelectorAll('#caseAttentionList [data-plate-key]').length,
                                        case_summary: document.querySelector('#caseSummary').textContent
                                    };
                                }""")

                            before = layout()
                            # Do not crop or change CSS to hide a product height defect.
                            # A full-page capture must end at the actual footer/padding,
                            # with only the normal minimum viewport height permitted.
                            expected_height = max(before["viewport_height"],
                                                  before["footer_bottom"] + before["main_padding_bottom"])
                            assert abs(before["main_bottom"] - before["footer_bottom"] - before["main_padding_bottom"]) <= 2, before
                            assert abs(before["document_height"] - expected_height) <= 2, before
                            png = page.screenshot(path=str(screenshots / name), full_page=True)
                            after = layout()
                            assert png[:8] == b"\x89PNG\r\n\x1a\n"
                            dimensions = {"width": int.from_bytes(png[16:20], "big"),
                                          "height": int.from_bytes(png[20:24], "big")}
                            measured = {"screenshot": name, "before": before, "after": after, "png": dimensions}
                            print(json.dumps(measured, ensure_ascii=False), flush=True)
                            (screenshots / (Path(name).stem + ".layout.json")).write_text(
                                json.dumps(measured, ensure_ascii=False, indent=2), encoding="utf-8")
                            assert abs(after["document_height"] - before["document_height"]) <= 2, measured
                            assert abs(dimensions["height"] - before["document_height"] * before["device_scale"]) <= 2, measured

                    page.goto(origin + "/#/camera-incidents/2")
                    expect(page.locator("#loginScreen")).to_be_visible()
                    expect(page.locator("#fleetDialog")).to_be_hidden()
                    login("operator")
                    expect(page.locator("#fleetDialogTitle")).to_have_text("Сбой камеры №2")
                    expect(page.locator("#fleetDialogBody")).to_contain_text("Synthetic recovered incident")
                    expect(page.locator("#fleetDialogBody")).to_contain_text("05:01:40 (UTC+5)")
                    expect(page.locator("#fleetDialogBody")).to_contain_text("1 мин 40 с")
                    snap("fleet-incident-deep-link.png")
                    page.reload()
                    expect(page.locator("#loginScreen")).to_be_visible()
                    assert page.evaluate("location.hash") == "#/camera-incidents/2"
                    login("operator")
                    expect(page.locator("#fleetDialogBody")).to_contain_text("Synthetic recovered incident")
                    page.evaluate("location.hash = '#/camera-incidents/999'")
                    expect(page.locator("#fleetDialogTitle")).to_have_text("Сбой камеры №999")
                    expect(page.locator("#fleetDialogBody .error-box")).to_be_visible()
                    page.evaluate("location.hash = '#/camera-incidents/1'")
                    expect(page.locator("#fleetDialogBody")).to_contain_text("Synthetic camera two")
                    page.keyboard.press("Escape")
                    expect(page.locator("#fleetDialog")).to_be_hidden()
                    assert page.evaluate("location.hash") == "#/camera-incidents"
                    page.locator("#tab-yellow").click()
                    checks.append("incident_deep_link_preserved_through_login_lookup_hashchange_missing_and_close")
                    expect(page.locator("#tab-settings")).to_be_hidden()
                    page.locator("#tab-home").click()
                    expect(page.locator("#operatorOverview")).to_contain_text("Камер в системе")
                    expect(page.locator("#operatorOverview")).to_contain_text("Последние события")
                    page.locator("#operatorOverview").get_by_role("button", name="Ожидают проверки", exact=False).click()
                    expect(page.locator("#caseMode")).to_have_value("pending")
                    page.locator("#assistantToggle").click()
                    expect(page.locator("#operatorOverview")).to_be_hidden()
                    expect(page.locator("#assistantQuestion")).to_be_focused()
                    page.locator("#assistantQuestion").fill("Какие камеры сейчас не работают?")
                    page.locator("#assistantSend").click()
                    expect(page.locator("#assistantHistory")).to_contain_text("CAM-02")
                    page.locator("#assistantQuestion").fill("Покажи её. И сделай отчёт по её отключениям за неделю")
                    page.locator("#assistantSend").click()
                    latest = page.locator("#assistantHistory article").last
                    expect(latest).to_contain_text("CAM-02")
                    with page.expect_download() as outage_report:
                        latest.get_by_role("button", name="Скачать PDF о сбоях").click()
                    assert outage_report.value.suggested_filename == "camera-incidents.pdf"
                    page.locator("#assistantQuestion").fill("Были по ней нарушения вчера?")
                    with page.expect_response(lambda r: r.url.endswith("/api/assistant") and r.request.method == "POST") as search:
                        page.locator("#assistantSend").click()
                    assert search.value.json()["search_scope"]["camera_id"] == "CAM-02"
                    page.locator("#assistantQuestion").fill("Сделай по ним PDF")
                    page.locator("#assistantSend").click()
                    with page.expect_download() as violations_report:
                        latest.get_by_role("button", name="Скачать PDF", exact=True).click()
                    assert violations_report.value.suggested_filename == "violations.pdf"
                    page.locator("#assistantQuestion").fill("Нарушения за сегодня по камерам 1 и 2")
                    with page.expect_response(lambda r: r.url.endswith("/api/assistant") and r.request.method == "POST") as grouped:
                        page.locator("#assistantSend").click()
                    assert grouped.value.json()["search_scope"]["camera_ids"] == ["CAM-01", "CAM-02"]
                    page.locator("#assistantQuestion").fill("Сделай по ним PDF")
                    page.locator("#assistantSend").click()
                    with page.expect_request(lambda r: "/api/reports/violations.pdf?" in r.url) as requested:
                        latest.get_by_role("button", name="Скачать PDF", exact=True).click()
                    assert parse_qs(urlsplit(requested.value.url).query)["camera_ids"] == ["CAM-01", "CAM-02"]
                    page.locator("#assistantNew").click()
                    expect(page.locator("#assistantHistory article")).to_have_count(0)
                    checks.append("assistant_contextual_camera_diagnostics_and_outage_pdf")
                    page.locator("#assistantShortcuts").get_by_role("button", name="Карта").click()
                    expect(page.locator("#regionalMapHost")).to_be_visible()
                    expect(page.locator("#assistantPanel")).to_be_visible()
                    allowed = ["PHONE-aaaaaaaaaaaaaaaa", "PHONE-bbbbbbbbbbbbbbbb"]
                    phone_items = [{"id": camera_id, "name": camera_id, "paired": True, "can_view": True}
                                   for camera_id in [*allowed, "PHONE-cccccccccccccccc"]]
                    page.route("**/api/assistant", lambda route: route.fulfill(json={
                        "section": "streams", "auto_open": True, "stream_ids": allowed,
                        "message": "Открываю сетку доступных потоков"}))
                    page.route("**/api/phone-cameras", lambda route: route.fulfill(json={"enabled": True, "items": phone_items}))
                    page.evaluate("""() => {
                        window.testWatchIds = [];
                        window.originalPhoneConnect = PhoneRTC.connect;
                        PhoneRTC.connect = async ({id}) => {
                            testWatchIds.push(id);
                            return {close: async () => {}, diagnostics: async () => ({})};
                        };
                    }""")
                    expect(page.locator("#assistantPanel")).to_be_visible()
                    page.locator("#assistantQuestion").fill("Покажи все потоки открытых камер")
                    page.locator("#assistantQuestion").press("Enter")
                    expect(page.locator(".phone-console[open] .phone-stream")).to_have_count(2)
                    page.wait_for_function("ids => testWatchIds.length === 2 && ids.every(id => testWatchIds.includes(id))", arg=allowed)
                    page.locator(".phone-console [data-close]").click()
                    page.evaluate("() => {PhoneRTC.connect = window.originalPhoneConnect;}")
                    page.unroute("**/api/assistant")
                    page.unroute("**/api/phone-cameras")
                    checks.append("assistant_opens_scoped_stream_grid_without_extra_clicks")
                    page.locator("#tab-parking").click()
                    expect(page.locator("#assistantPanel")).to_be_visible()
                    page.locator("#assistantQuestion").fill("Карточка №1")
                    page.locator("#assistantSend").click()
                    with page.expect_download() as download:
                        page.locator("#assistantHistory").get_by_role("button", name="Скачать PDF").click()
                    assert download.value.suggested_filename == "violation-1.pdf"
                    assert download.value.path().read_bytes().startswith(b"%PDF-")
                    page.locator("#assistantHistory").get_by_role("button", name="№1 ·", exact=False).click()
                    expect(page.locator("#recordTitle")).to_have_text("Карточка №1")
                    assert page.evaluate("location.hash") == "#/violations/1"
                    page.keyboard.press("Escape")
                    checks.append("assistant_map_card_from_parking_and_authenticated_pdf_download")
                    original_config = cfg_path.read_bytes()
                    telegram_fixture = json.loads(original_config)
                    telegram_fixture["notifications"]["telegram_enabled"] = True
                    telegram_fixture["notifications"]["recipients"]["telegram"] = [
                        {"id": "pdf-test", "label": "Synthetic PDF contact", "target": "123456",
                         "enabled": True, "topics": ["violations"]},
                    ]
                    cfg_path.write_text(json.dumps(telegram_fixture), encoding="utf-8")
                    try:
                        expect(page.locator("#assistantPanel")).to_be_visible()
                        page.locator("#assistantQuestion").fill("Отправь карточку №2 в Telegram")
                        page.locator("#assistantSend").click()
                        turn = page.locator("#assistantHistory article").filter(has_text="Отправь карточку №2")
                        turn.get_by_role("button", name="Подготовить отправку PDF в Telegram").click()
                        expect(page.locator("#telegramCardRecipient")).to_have_value("pdf-test")
                        page.locator("#telegramCardPrepare").click()
                        expect(page.locator("#telegramCardPdf")).to_have_attribute("src", re.compile(r"^blob:"))
                        expect(page.locator("#telegramCardTo")).to_contain_text("Synthetic PDF contact")
                        with closing(sqlite3.connect(db_path)) as db, db:
                            assert db.execute("SELECT COUNT(*) FROM notification_jobs WHERE source_table='telegram_card_drafts'").fetchone() == (0,)
                        page.locator("#telegramCardConfirm").click()
                        expect(page.locator("#telegramCardStatus")).to_contain_text("Поставлено в очередь")
                        with closing(sqlite3.connect(db_path)) as db, db:
                            query = "SELECT status, attempts FROM notification_jobs WHERE source_table='telegram_card_drafts'"
                            assert db.execute(query).fetchall() == [("pending", 0)]
                        page.locator("#telegramCardClose").click()
                        page.locator("#assistantClose").click()
                    finally:
                        cfg_path.write_bytes(original_config)
                    checks.append("assistant_previews_exact_pdf_contact_before_explicit_telegram_enqueue")
                    page.locator("#tab-parking").click()
                    page.locator("#journalAnalytics summary").click()
                    expect(page.locator("#analyticsScope")).to_be_visible()
                    expect(page.locator("#analyticsScope")).to_contain_text("статус применяются только к журналу")
                    current_case("123")
                    expect(page.locator('#caseList [data-plate-key="123ABC01"]')).to_have_count(1)
                    expect(page.locator('#caseList [data-plate-key="123ABC01"]')).to_contain_text("CAM-01")
                    expect(page.locator('#caseList [data-plate-key="123ABC01"]')).to_contain_text("CAM-02")
                    page.locator('[data-open-case="123ABC01"]').click()
                    expect(page.locator("#fleetDialog [data-source-event]")).to_have_count(2)
                    page.locator('#fleetDialog [data-open-fleet-event="1"]').click()
                    expect(page.locator("#humanReviewForm")).to_have_count(0)
                    expect(page.locator("#evidence-detected")).to_be_visible()
                    expect(page.locator("#evidence-fixed")).to_be_visible()
                    page.locator("#closeCardButton").click()
                    current_case("")
                    expect(page.locator("#caseList [data-plate-key]")).to_have_count(20)
                    page.locator('#casePager [data-page="next"]').click()
                    expect(page.locator("#caseList [data-plate-key]")).to_have_count(1)
                    page.locator("#caseQuery").fill("123")
                    page.locator("#casesRefresh").click()
                    expect(page.locator('#caseList [data-plate-key="229ABC01"]')).to_have_count(1)
                    page.locator("#casesFilter button[type=submit]").click()
                    expect(page.locator('#caseList [data-plate-key="123ABC01"]')).to_have_count(1)
                    current_case("")
                    page.locator('#casePager [data-page="next"]').click()
                    expect(page.locator('#caseList [data-plate-key="229ABC01"]')).to_have_count(1)
                    page.locator('#casePager [data-page="previous"]').click()
                    expect(page.locator("#caseList [data-plate-key]")).to_have_count(20)
                    current_case("123")
                    expect(page.locator("#caseList [data-plate-key]")).to_have_count(1)
                    expect(page.locator("#caseAttentionList [data-plate-key]")).to_have_count(0)
                    expect(page.locator("#caseSummary")).to_contain_text("Всего групп по фильтру: 1.")
                    snap("fleet-cases-desktop.png")
                    page.set_viewport_size({"width": 375, "height": 900})
                    expect(page.locator('#caseList [data-plate-key="123ABC01"]')).to_be_visible()
                    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
                    snap("fleet-cases-mobile.png")
                    page.set_viewport_size({"width": 1440, "height": 1100})
                    checks.append("unique_board_pagination_operator_read_only_and_mobile_layout")

                    refresh_synthetic_health()
                    page.locator("#tab-cameras").click()
                    expect(page.locator("#fleetCameraList [data-camera-id]")).to_have_count(20)
                    expect(page.locator("#fleetServiceSummary")).to_contain_text("Превышен лимит")
                    expect(page.locator("#fleetServiceSummary")).to_contain_text("Отправка уведомлений")
                    expect(page.locator('#fleetCameraList [data-camera-id="CAM-03"]')).to_contain_text("завершена штатно")
                    expect(page.locator('#fleetCameraList [data-camera-id="CAM-02"]')).to_contain_text("Координаты не заданы")
                    expect(page.locator('#fleetCameraList [data-camera-id="CAM-02"]')).to_contain_text("Обработчик не запущен")
                    expect(page.locator('#fleetCameraList [data-camera-id="CAM-04"]')).to_contain_text("<img src=x")
                    assert page.evaluate("window.fleetInjected === undefined")
                    page.locator("#tab-map").click()
                    expect(page.locator("#fleetMap")).to_be_visible()
                    expect(page.locator("#fleetMap [data-map-marker]")).to_have_count(1)
                    assert not external_requests, external_requests
                    page.locator("#mapTiles").check()
                    expect(page.locator("#mapStatus")).to_contain_text("недоступна")
                    expect(page.locator("#fleetMap [data-map-marker]")).to_have_count(1)
                    assert external_requests and all(url.startswith("https://tile.openstreetmap.org/") for url in external_requests)
                    assert all("Synthetic" not in url and "123ABC" not in url and "CAM-" not in url for url in external_requests)
                    snap("fleet-map-fallback.png")
                    page.locator("#mapTiles").uncheck()
                    page.locator("#openIncidents").click()
                    page.locator('[data-open-incident="1"]').click()
                    expect(page.locator("#fleetDialogBody")).to_contain_text("Synthetic camera two")
                    expect(page.locator("#fleetDialogBody")).to_contain_text("Последнее исправное")
                    expect(page.locator("#fleetDialogBody")).to_contain_text("Обработчик не запущен")
                    expect(page.locator("#fleetDialogBody")).to_contain_text("В очереди")
                    expect(page.locator("#fleetDialogBody")).to_contain_text("Точный момент физического отключения может отличаться")
                    page.locator("#closeFleetDialog").click()
                    page.locator("#tab-cameras").click()
                    page.locator('#cameraPager [data-page="next"]').click()
                    expect(page.locator("#fleetCameraList [data-camera-id]")).to_have_count(7)
                    expect(page.locator("#mapEmpty")).to_be_hidden()
                    expect(page.locator('#fleetMap [data-map-marker="CAM-01"]')).to_have_count(1)
                    page.locator("#cameraQuery").fill("CAM-01")
                    page.locator("#camerasRefresh").click()
                    expect(page.locator("#fleetCameraList [data-camera-id]")).to_have_count(7)
                    page.locator("#camerasFilter button[type=submit]").click()
                    expect(page.locator('#fleetCameraList [data-camera-id="CAM-01"]')).to_have_count(1)
                    page.locator("#openIncidents").click()
                    page.locator("#incidentCamera").select_option("CAM-01")
                    page.locator("#camerasRefresh").click()
                    expect(page.locator('[data-open-incident="1"]')).to_have_count(1)
                    page.locator("#incidentsFilter button[type=submit]").click()
                    expect(page.locator('[data-open-incident="1"]')).to_have_count(0)
                    page.locator("#incidentCamera").select_option("")
                    page.locator("#incidentsFilter button[type=submit]").click()
                    page.locator("#tab-cameras").click()
                    page.locator("#cameraQuery").fill("")
                    refresh_synthetic_health()
                    page.locator("#cameraHealth").select_option("offline")
                    page.locator("#camerasFilter button[type=submit]").click()
                    expect(page.locator("#fleetCameraList [data-camera-id]")).to_have_count(1)
                    expect(page.locator('#fleetCameraList [data-camera-id="CAM-02"]')).to_be_visible()
                    snap("fleet-camera-incidents.png")
                    checks.append("camera_pages_real_coordinates_opt_in_tiles_fallback_incident_times_and_status_filter")

                    page.locator("#logoutButton").click()
                    login("inspector")
                    expect(page.locator("#tab-settings")).to_be_hidden()
                    open_event(50)
                    page.locator("#reviewPlate").fill("789 XYZ 01")
                    page.locator("#reviewNote").fill("Synthetic inspector confirms distinct test frames")
                    page.locator("#saveHumanReview").click()
                    expect(page.locator("#humanReviewSummary")).to_contain_text("Подтверждено сотрудником")
                    current = api("/api/violations/50", inspector)
                    api("/api/violations/50/review", inspector, {"action": "reject", "note": "Synthetic concurrent second inspector", "expected_version": current["review"]["version"]})
                    page.locator("#reviewAction").select_option("resolve")
                    page.locator("#reviewNote").fill("Synthetic stale decision must not overwrite")
                    page.locator("#saveHumanReview").click()
                    expect(page.locator("#humanReviewError")).to_be_visible()
                    expect(page.locator("#reviewNote")).to_have_value("Synthetic stale decision must not overwrite")
                    assert api("/api/violations/50", inspector)["review"]["state"] == "rejected"
                    page.locator("#closeCardButton").click()
                    open_event(51)
                    expect(page.locator('[data-evidence="fixed"] [data-state="missing"]')).to_be_visible()
                    page.locator("#reviewPlate").fill("987 XYZ 01")
                    page.locator("#reviewNote").fill("Synthetic corrupt evidence must reject confirmation")
                    page.locator("#saveHumanReview").click()
                    expect(page.locator("#humanReviewError")).to_be_visible()
                    assert api("/api/violations/51", inspector)["review"]["state"] == "pending"
                    page.locator("#reviewAction").select_option("reject")
                    page.locator("#saveHumanReview").click()
                    expect(page.locator("#humanReviewSummary")).to_contain_text("Отклонено сотрудником")
                    page.locator("#closeCardButton").click()
                    open_event(1)
                    page.locator("#reviewAction").select_option("resolve")
                    page.locator("#reviewNote").fill("Synthetic verified handling of only this camera episode")
                    page.locator("#saveHumanReview").click()
                    expect(page.locator("#humanReviewSummary")).to_contain_text("Устранено / закрыто")
                    page.locator("#reviewHistoryButton").click()
                    expect(page.locator("#fleetDialog [data-review-version]")).to_have_count(2)
                    expect(page.locator("#fleetDialogBody")).to_contain_text("Synthetic verified handling")
                    page.locator("#closeFleetDialog").click()
                    page.locator("#closeCardButton").click()
                    board = api("/api/cases?q=123", inspector)
                    assert board["items"][0]["event_count"] == 1
                    evidence[2][1].write_bytes(b"\xff\xd8\xff")
                    current_case("123")
                    expect(page.locator('#caseList [data-plate-key]')).to_have_count(0)
                    expect(page.locator('#caseAttentionList [data-plate-key]')).to_have_count(1)
                    expect(page.locator('#caseAttentionList [data-plate-key="123ABC01"]')).to_have_count(1)
                    expect(page.locator("#caseSummary")).to_contain_text("Всего групп по фильтру: 1.")
                    snap("fleet-evidence-attention.png")
                    checks.append("inspector_review_conflict_invalid_jpeg_resolve_one_event_and_changed_evidence_attention")

                    page.locator("#logoutButton").click()
                    login("admin")
                    page.locator("#tab-settings").click()
                    page.locator("#settingsNotifications").click()
                    expect(page.locator("#saveNotifications")).to_be_enabled()
                    expect(page.locator("#notificationChannels input[type=password]")).to_have_count(0)
                    page.locator("#legacyNotificationRoutes > summary").click()
                    for channel, target in [("telegram", "-1001234567890"), ("gmail", "synthetic-team@example.invalid"), ("whatsapp", "+15555550123")]:
                        page.locator(f"#notify-{channel}-enabled").check()
                        page.locator(f'[data-add-recipient="{channel}"]').click()
                        row = page.locator(f"#notify-{channel}-recipients .recipient-card").last
                        row.locator('[data-field="label"]').fill("Synthetic " + channel + " team")
                        row.locator('[data-field="target"]').fill(target)
                    page.locator('#notify-telegram-recipients [data-topic="violations"]').check()
                    page.locator('#notify-gmail-recipients [data-topic="camera_recovered"]').uncheck()
                    page.locator("#notify-whatsapp-template").fill("synthetic_camera_alert")
                    page.locator("#notify-whatsapp-language").fill("ru")
                    page.locator("#saveLegacyNotifications").click()
                    expect(page.locator("#notificationResult")).to_be_visible()
                    expect(page.locator("#notify-gmail-readiness")).to_contain_text("заполнена")
                    expect(page.locator("#notify-whatsapp-readiness")).to_contain_text("Доставка здесь не проверялась")
                    expect(page.locator('#notify-whatsapp-recipients [data-field="target"]')).to_have_value("+15555550123")
                    stored = json.loads(cfg_path.read_text(encoding="utf-8"))
                    assert all(stored["notifications"][name + "_enabled"] for name in ("telegram", "gmail", "whatsapp"))
                    assert stored["notifications"]["recipients"]["gmail"][0]["topics"] == ["camera_offline"]
                    assert stored["notifications"]["recipients"]["whatsapp"][0]["target"] == "15555550123"
                    for channel in ("telegram", "gmail", "whatsapp"):
                        section = page.locator(f'[data-channel-settings="{channel}"]')
                        send = section.get_by_role("button", name="Отправить тест")
                        expect(send).to_be_disabled()
                        select = section.get_by_label("Получатель теста")
                        select.select_option(index=1)
                        page.once("dialog", lambda dialog: dialog.dismiss())
                        send.click()
                        expect(section.get_by_role("status")).to_have_text("Тестов пока нет.")
                        page.once("dialog", lambda dialog: dialog.accept())
                        send.click()
                        expect(section.get_by_role("status")).to_contain_text("Тест в очереди")
                        section.get_by_role("button", name="Проверить статус").click()
                        expect(section.get_by_role("status")).to_contain_text("Последний тест")
                        if channel != "telegram":
                            section.locator("details > summary").click()
                            expect(section.get_by_role("button", name="Открыть команду")).to_be_visible()
                    with closing(sqlite3.connect(db_path)) as db:
                        jobs = db.execute("SELECT channel,status,attempts FROM notification_jobs WHERE source_table='notification_tests' ORDER BY channel").fetchall()
                        assert jobs == [(name, "pending", 0) for name in ("gmail", "telegram", "whatsapp")]
                    snap("fleet-notification-tests.png")
                    checks.append("admin_guides_confirm_cancel_enqueue_exactly_one_test_per_platform_and_read_status")
                    # A duplicate destination must show the real server validation message.
                    page.locator('[data-add-recipient="telegram"]').click()
                    duplicate = page.locator("#notify-telegram-recipients .recipient-card").last
                    duplicate.locator('[data-field="label"]').fill("Synthetic duplicate route")
                    duplicate.locator('[data-field="target"]').fill("-1001234567890")
                    page.locator("#saveLegacyNotifications").click()
                    expect(page.locator("#notificationError")).to_contain_text("не должны повторяться")
                    duplicate.locator(".recipient-remove").click()
                    # Saving normalized WhatsApp destinations again must remain browser-valid.
                    page.locator("#saveNotifications").click()
                    expect(page.locator("#notificationResult")).to_be_visible()
                    snap("fleet-notification-settings.png")
                    page.set_viewport_size({"width": 390, "height": 844})
                    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
                    snap("fleet-settings-mobile.png")
                    page.set_viewport_size({"width": 1440, "height": 1100})
                    checks.append("admin_channel_selection_recipients_topics_env_readiness_and_normalized_resave")

                    page.locator("#settingsCameras").click()
                    page.locator("#reloadCameraSettings").click()
                    expect(page.locator("#newCamera")).to_be_enabled()
                    page.locator('[data-edit-camera="CAM-01"]').click()
                    page.locator("#cameraEditAddress").fill("Synthetic draft camera address")
                    page.locator('[data-camera-editor-pane="source"]').click()
                    page.locator("#cameraSourceMode").select_option("environment")
                    page.locator("#cameraSourceEnv").fill("CAMERA_DRAFT_SOURCE")
                    page.locator('[data-edit-camera="CAM-02"]').click()
                    page.locator('[data-edit-camera="CAM-01"]').click()
                    expect(page.locator("#cameraEditAddress")).to_have_value("Synthetic draft camera address")
                    page.locator('[data-camera-editor-pane="source"]').click()
                    expect(page.locator("#cameraSourceMode")).to_have_value("environment")
                    expect(page.locator("#cameraSourceEnv")).to_be_visible()
                    expect(page.locator("#cameraSourceEnv")).to_have_value("CAMERA_DRAFT_SOURCE")
                    page.locator('[data-camera-editor-pane="overview"]').click()
                    page.locator("#cameraEditAddress").fill("Synthetic camera one")
                    page.locator("#cameraEditLatitude").fill("47.91")
                    page.locator("#saveCameraMetadata").click()
                    expect(page.locator("#cameraEditResult")).to_contain_text("Перезапуск обработчиков не требуется")
                    expect(page.locator("#cameraSourceEnv")).to_have_value("CAMERA_DRAFT_SOURCE")
                    page.locator("#newCamera").click()
                    page.locator("#cameraEditId").fill("CAM-NEW")
                    page.locator("#cameraEditAddress").fill("Synthetic new location, coordinates entered by test")
                    page.locator("#cameraEditLatitude").fill("0")
                    page.locator("#cameraEditLongitude").fill("0")
                    page.locator("#cameraEditMonitoring").check()
                    page.locator("#saveCameraMetadata").click()
                    expect(page.locator("#cameraEditResult")).to_be_visible()
                    expect(page.locator("#cameraEditId")).to_have_attribute("readonly", "")
                    page.locator('[data-camera-editor-pane="source"]').click()
                    page.locator("#cameraSourceMode").select_option("environment")
                    page.locator("#cameraSourceEnv").fill("CAMERA_FIXTURE_SOURCE")
                    pending_sources = []
                    def hold_source(route):
                        pending_sources.append(route)
                    context.route("**/api/admin/camera-sources/CAM-NEW", hold_source)
                    with page.expect_request("**/api/admin/camera-sources/CAM-NEW"):
                        page.locator("#saveCameraSource").click()
                    expect(page.locator('[data-edit-camera="CAM-02"]')).to_be_disabled()
                    page.locator('[data-edit-camera="CAM-02"]').evaluate("button => button.click()")
                    expect(page.locator("#cameraEditId")).to_have_value("CAM-NEW")
                    assert len(pending_sources) == 1
                    pending_sources.pop().continue_()
                    context.unroute("**/api/admin/camera-sources/CAM-NEW", hold_source)
                    expect(page.locator("#cameraSourceResult")).to_contain_text("Камера CAM-NEW")
                    expect(page.locator('[data-edit-camera="CAM-02"]')).to_be_enabled()
                    stored = json.loads(cfg_path.read_text(encoding="utf-8"))
                    assert len(stored["cameras"]) == 28
                    assert next(camera for camera in stored["cameras"] if camera["id"] == "CAM-01")["stream_url"] == private_source
                    assert next(camera for camera in stored["cameras"] if camera["id"] == "CAM-NEW")["stream_url"] == "ENV:CAMERA_FIXTURE_SOURCE"
                    assert "never-show-private" not in page.locator("body").inner_text()
                    page.locator("#settingsNotifications").click()
                    page.locator("#notificationsOpenTiming").click()
                    expect(page.locator("#settingThreshold")).to_be_focused()
                    page.locator("#settingThreshold").fill("121")
                    page.locator("#settingCure").fill("61")
                    expect(page.locator("#processingTiming")).to_contain_text("121 + 61 = 182")
                    page.locator("#processingForm details summary").click()
                    page.locator("#settingFailure").fill("20")
                    page.locator("#saveProcessing").click()
                    expect(page.locator("#processingResult")).to_be_visible()
                    stored = json.loads(cfg_path.read_text(encoding="utf-8"))
                    assert stored["yellow_line"]["threshold_n_sec"] == 121
                    assert stored["yellow_line"]["cure_sec"] == 61
                    assert stored["monitoring"]["failure_after_sec"] == 20
                    # A newer config revision must protect a stale notification form.
                    page.locator("#settingsNotifications").click()
                    page.locator('#notify-telegram-recipients [data-field="label"]').fill("Synthetic draft survives conflict")
                    page.locator("#saveNotifications").click()
                    expect(page.locator("#notificationError")).to_be_visible()
                    expect(page.locator('#notify-telegram-recipients [data-field="label"]')).to_have_value("Synthetic draft survives conflict")
                    page.locator("#tab-cameras").click()
                    page.locator("#tab-settings").click()
                    page.locator("#settingsNotifications").click()
                    expect(page.locator('#notify-telegram-recipients [data-field="label"]')).to_have_value("Synthetic draft survives conflict")
                    pending_settings = []
                    def hold_notification_save(route):
                        if route.request.method == "PUT":
                            pending_settings.append(route)
                        else:
                            route.continue_()
                    context.route("**/api/admin/notification-platforms", hold_notification_save)
                    with page.expect_request(lambda request: request.url.endswith("/api/admin/notification-platforms") and request.method == "PUT"):
                        page.locator("#saveNotifications").click()
                    expect(page.locator("#saveNotifications")).to_be_disabled()
                    page.locator("#tab-cameras").click()
                    page.locator("#tab-settings").click()
                    page.locator("#settingsNotifications").click()
                    expect(page.locator("#saveNotifications")).to_be_enabled()
                    expect(page.locator("#notificationError")).to_contain_text("Изменения могли сохраниться")
                    expect(page.locator('#notify-telegram-recipients [data-field="label"]')).to_have_value("Synthetic draft survives conflict")
                    for pending in pending_settings:
                        pending.abort()
                    context.unroute("**/api/admin/notification-platforms", hold_notification_save)
                    with closing(sqlite3.connect(db_path)) as db:
                        assert db.execute("SELECT status, attempts FROM notification_jobs WHERE id=1").fetchone() == ("pending", 0)
                        assert db.execute("SELECT COUNT(*) FROM violations WHERE id IN (1,2)").fetchone()[0] == 2
                    checks.append("camera_drafts_async_editor_guard_metadata_source_monitor_policy_and_interrupted_save_recovery")
                    page.locator("#logoutButton").click()
                    login("operator")
                    expect(page.locator("#tab-settings")).to_be_hidden()
                    assert "synthetic-team@example.invalid" not in page.content()
                    assert not errors, errors
                    checks.append("logout_clears_admin_recipient_data_no_javascript_errors_no_dispatch")
                    browser.close()
            except Exception:
                log.flush()
                log.seek(0)
                print(log.read(), file=sys.stderr)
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
    print(json.dumps({"checks": checks, "passed": len(checks), "fixture": "synthetic; no CV, real cameras or external delivery"}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chromium", help="Optional path to a real Chromium executable")
    parser.add_argument("--screenshots", type=Path)
    parser.add_argument("--preflight-only", action="store_true", help="Only validate the real API fixture; does not run or claim browser checks")
    arguments = parser.parse_args()
    run(arguments.chromium, arguments.screenshots, arguments.preflight_only)
