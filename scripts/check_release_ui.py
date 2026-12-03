"""Browser acceptance for release functions on synthetic, isolated local data.

No CV models, cameras or notification dispatcher are started. Real API/database
round-trips validate UI integration; only failure cases intercept API responses.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request

import cv2
import numpy as np
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def run(chromium: str | None, screenshots: Path | None):
    checks = []
    with tempfile.TemporaryDirectory(prefix="ulytau-release-ui-") as directory:
        work = Path(directory)
        frames, runtime = work / "frames", work / "runtime"
        previews = frames / "previews"
        previews.mkdir(parents=True)
        runtime.mkdir()
        settings_path = work / "settings.json"
        cfg = json.loads((ROOT / "backend/tests/fixtures/synthetic_settings.json").read_text(encoding="utf-8"))
        cfg["notifications"] = {"telegram_enabled": False, "email_enabled": False}
        cfg["cameras"] = [
            {"id": "CAM-Y", "address": "Synthetic yellow camera", "role": "yellow_line", "fps_process": 5},
            {"id": "CAM-Z", "address": "Synthetic camera without frame", "role": "yellow_line", "fps_process": 5},
            {"id": "CAM-P", "address": "Synthetic parking camera", "role": "parking", "fps_process": 5},
        ]
        cfg["zones"] = [
            {"id": "z-y", "name": "Yellow test zone", "kind": "forbidden", "camera_id": "CAM-Y", "polygon": [[.1, .1], [.9, .1], [.9, .9]]},
            {"id": "z-z", "name": "Other camera zone", "kind": "forbidden", "camera_id": "CAM-Z", "polygon": [[.2, .2], [.8, .2], [.8, .8]]},
            {"id": "z-p", "name": "Parking test zone", "kind": "paid", "camera_id": "CAM-P", "polygon": [[.1, .1], [.9, .1], [.9, .9]]},
        ]
        settings_path.write_text(json.dumps(cfg), encoding="utf-8")
        env = dict(os.environ, ULYTAU_ENV="production", ULYTAU_DB=str(work / "test.sqlite3"),
                   ULYTAU_CONFIG=str(settings_path), ULYTAU_FRAMES=str(frames), ULYTAU_RUNTIME=str(runtime),
                   ULYTAU_SECRET="synthetic-release-browser-secret-not-for-deployment",
                   ULYTAU_OPERATOR_PW="synthetic-operator-password-2026",
                   ULYTAU_ADMIN_PW="synthetic-admin-password-2026",
                   ULYTAU_INSPECTOR_PW="synthetic-inspector-password-2026",
                   TELEGRAM_BOT_TOKEN="", TELEGRAM_CHAT_ID="", SMTP_PASSWORD="", PYTHONIOENCODING="utf-8")
        frame = np.full((180, 320, 3), (35, 45, 55), dtype=np.uint8)
        cv2.putText(frame, "SYNTHETIC UI TEST", (10, 80), cv2.FONT_HERSHEY_SIMPLEX, .6, (255, 255, 255), 1)
        preview = previews / (hashlib.sha256(b"CAM-Y").hexdigest() + ".jpg")
        assert cv2.imwrite(str(preview), frame)
        status_path = runtime / (hashlib.sha256(b"CAM-Y").hexdigest() + ".json")
        status = {"camera_id": "CAM-Y", "state": "running", "updated_at": time.time() - 90,
                  "frames": 10, "detector_ready": True, "ocr_ready": False, "error_code": None,
                  "source_kind": "live", "last_frame_received_at": time.time() - 90,
                  "frame_age_seconds": .1, "dropped_frames": 7,
                  "capture_state": "running", "max_frame_age_seconds": 2.0}
        status_path.write_text(json.dumps(status), encoding="utf-8")
        with socket.socket() as available:
            available.bind(("127.0.0.1", 0))
            port = available.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        with (work / "server.log").open("w+b") as log:
            server = subprocess.Popen([sys.executable, "-m", "uvicorn", "backend.app.main:app",
                                       "--host", "127.0.0.1", "--port", str(port)],
                                      cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
                                      creationflags=getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0))
            try:
                for _ in range(100):
                    try:
                        with urllib.request.urlopen(origin + "/api/health", timeout=1):
                            break
                    except OSError:
                        if server.poll() is not None:
                            raise RuntimeError("Isolated API exited before readiness")
                        time.sleep(.1)
                else:
                    raise RuntimeError("Isolated API did not start")
                # Initialize migrations through the actual authenticated API.
                request = urllib.request.Request(origin + "/api/login", data=json.dumps({
                    "username": "admin", "password": env["ULYTAU_ADMIN_PW"]}).encode(),
                    headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(request) as response:
                    token = json.load(response)["token"]
                with urllib.request.urlopen(urllib.request.Request(origin + "/api/violations",
                                             headers={"Authorization": "Bearer " + token})):
                    pass
                now = int(time.time()) - 600
                with closing(sqlite3.connect(work / "test.sqlite3")) as db, db:
                    for vid, kind in ((1, "review"), (2, "fixed"), (3, "review")):
                        db.execute("INSERT INTO violations(id,plate,plate_valid,conf,gate,status,camera_id,zone,address,"
                                   "detected_t,fixed_t,shot_detect,shot_fix,hour,created_at,review_reason) "
                                   "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   (vid, "689 BAK 20", 1, .9, "review", kind, "CAM-Y", "Yellow test zone",
                                    "Synthetic address", now, now + 60 if kind == "fixed" else None,
                                    str(preview), str(preview) if kind == "fixed" else None,
                                    now // 3600 % 24, now, "observation_gap" if kind == "review" else ""))
                    db.execute("INSERT INTO episode_guards(camera_id,zone_id,plate,box,violation_id,updated_t) VALUES(?,?,?,?,?,?)",
                               ("CAM-Y", "z-y", "689 BAK 20", "[30,30,70,70]", 2, now))
                    for pid, kind in ((1, "review"), (2, "open"), (3, "completed")):
                        complete = kind == "completed"
                        db.execute("INSERT INTO parkings(id,plate,plate_valid,conf,camera_id,zone,enter_t,exit_t,"
                                   "duration_sec,paid_min,amount,shot_in,shot_out,sent,hour,created_at,status,review_reason) "
                                   "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   (pid, "689 BAK 20", 1, .9, "CAM-P", "Parking test zone", now,
                                    now + 1200 if complete else None, 1200 if complete else None,
                                    5 if complete else None, 100 if complete else None,
                                    str(preview), str(preview) if complete else None, 0,
                                    now // 3600 % 24, now, kind, "track_lost" if kind == "review" else ""))
                    db.execute("INSERT INTO notification_jobs(id,source_table,source_id,channel,status,attempts,text,"
                               "next_attempt_t,created_t,updated_t,last_error) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                               (1, "violations", 2, "telegram", "uncertain", 1, "Synthetic test only",
                                now, now, now, "delivery_interrupted"))
                with sync_playwright() as playwright:
                    launch = {"headless": True}
                    if chromium:
                        launch["executable_path"] = chromium
                    browser = playwright.chromium.launch(**launch)
                    context = browser.new_context(viewport={"width": 1440, "height": 1100},
                                                  timezone_id="Asia/Qyzylorda", accept_downloads=True)
                    context.route("**/*", lambda route: route.continue_()
                                  if route.request.url.startswith(origin + "/") else route.abort())
                    page = context.new_page()
                    errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.goto(origin + "/#/violations/1")
                    page.locator("#username").fill("admin")
                    page.locator("#password").fill(env["ULYTAU_ADMIN_PW"])
                    page.locator("#loginButton").click()
                    expect(page.locator("#recordDialog")).to_be_visible()
                    expect(page.locator("#recordBody")).to_contain_text("Прервано непрерывное наблюдение")
                    page.locator("#dismissRecord-note").fill("Synthetic operator review: no conclusive observation")
                    page.locator("#dismissRecord").click()
                    expect(page.locator("#recordBody")).to_contain_text("Отклонено оператором")
                    with closing(sqlite3.connect(work / "test.sqlite3")) as db, db:
                        assert db.execute("SELECT status FROM violations WHERE id=1").fetchone()[0] == "dismissed"
                    page.locator("#closeCardButton").click()
                    checks.append("deep_link_login_and_review_decision_persisted")
                    expect(page.locator("#cameraList")).to_contain_text("Нет свежего подтверждения работы")
                    status["updated_at"] = time.time()
                    status["last_frame_received_at"] = status["updated_at"] - .1
                    status_path.write_text(json.dumps(status), encoding="utf-8")
                    page.locator("#refreshButton").click()
                    expect(page.locator("#cameraList")).to_contain_text("Обрабатывает кадры")
                    expect(page.locator("#cameraList")).to_contain_text("принят приложением")
                    expect(page.locator("#cameraList")).to_contain_text("пропущено промежуточных кадров: 7")
                    if screenshots:
                        screenshots.mkdir(parents=True, exist_ok=True)
                        page.screenshot(path=str(screenshots / "release-desktop.png"), full_page=True)
                    checks.append("stale_worker_state_and_live_reception_age_are_distinct")

                    page.locator('button[data-open-record="2"]').click()
                    expect(page.locator("#recordBody")).to_contain_text("может создать дубликат")
                    page.locator("#retryNotification-1-note").fill("Synthetic test: explicitly approve queue retry")
                    page.locator("#retryNotification-1").click()
                    expect(page.locator('[data-notification-id="1"]')).to_contain_text("В очереди")
                    page.locator("#releaseGuard-note").fill("Synthetic fixture: empty zone independently verified")
                    page.locator("#releaseGuard").click()
                    expect(page.locator("#releaseGuard")).to_have_count(0)
                    with closing(sqlite3.connect(work / "test.sqlite3")) as db, db:
                        assert db.execute("SELECT status FROM notification_jobs WHERE id=1").fetchone()[0] == "pending"
                        assert db.execute("SELECT status FROM violations WHERE id=2").fetchone()[0] == "fixed"
                        assert db.execute("SELECT COUNT(*) FROM episode_guards WHERE violation_id=2 AND released_t IS NULL").fetchone()[0] == 0
                    page.locator("#closeCardButton").click()
                    checks.append("explicit_notification_retry_and_guard_release_are_audited")

                    page.locator("#statusFilter").select_option("fixed")
                    page.locator("#applyFilters").click()
                    expect(page.locator("#journalBody tr[data-record-id]")).to_have_count(1)
                    page.locator("#tab-reports").click()
                    expect(page.locator("#reportTools")).to_be_visible()
                    expect(page.locator("#journalCard")).to_be_hidden()
                    for ext, button, signature in (("xlsx", "exportXlsx", b"PK"), ("pdf", "exportPdf", b"%PDF")):
                        with page.expect_download() as event:
                            page.locator("#" + button).click()
                        download = event.value
                        target = work / ("export." + ext)
                        download.save_as(target)
                        assert target.read_bytes().startswith(signature)
                    checks.append("authenticated_xlsx_and_pdf_downloads_for_applied_filters")

                    page.go_back()
                    expect(page.locator("#journalCard")).to_be_visible()
                    page.go_forward()
                    expect(page.locator("#reportTools")).to_be_visible()
                    page.locator("#tab-yellow").click()
                    page.locator("#cameraList").locator("..").locator("summary").click()
                    page.locator('[data-edit-zones="CAM-Y"]').click()
                    expect(page.locator("#zoneCanvas")).to_be_visible()
                    expect(page.locator("#zoneFrameTime")).to_contain_text("Сохранённый кадр")
                    page.locator("#newZone").click()
                    malicious_name = '<img src=x onerror="window.zoneInjected=1">'
                    page.locator("#zoneName").fill(malicious_name)
                    page.locator("#zoneStopThreshold").fill("17")
                    for x, y in ((.1, .2), (.8, .2), (.8, .8)):
                        if not page.locator("#zoneCoordinates").evaluate("(details) => details.open"):
                            page.locator("#zoneCoordinates summary").click()
                        page.locator("#zoneX").fill(str(x))
                        page.locator("#zoneY").fill(str(y))
                        page.locator("#addZonePoint").click()
                    page.locator("#zoneStopThreshold").fill("0")
                    page.locator("#saveZones").click()
                    expect(page.locator("#zoneError")).to_contain_text("86 400 секунд")
                    page.locator("#zoneStopThreshold").fill("17")
                    page.locator("#saveZones").click()
                    expect(page.locator("#zoneSuccess")).to_be_visible()
                    stored = json.loads(settings_path.read_text())
                    assert [z for z in stored["zones"] if z["camera_id"] == "CAM-Z"] == [cfg["zones"][1]]
                    new_zone = next(z for z in stored["zones"] if z["name"] == malicious_name)
                    assert new_zone["polygon"] == [[.1, .2], [.8, .2], [.8, .8]]
                    assert page.evaluate("window.zoneInjected === undefined")
                    expect(page.locator("#zoneName")).to_be_enabled()
                    page.locator("#zoneName").fill("Draft should survive conflict")
                    editor_headers = {"Authorization": "Bearer " + token}
                    with urllib.request.urlopen(urllib.request.Request(origin + "/api/settings",
                                                 headers=editor_headers), timeout=5) as current_response:
                        editor_headers["If-Match"] = current_response.headers["ETag"]
                        threshold = json.load(current_response)["yellow_line"]["threshold_n_sec"]
                    editor_headers["Content-Type"] = "application/json"
                    change = json.dumps({"yellow_line": {"threshold_n_sec": threshold + 1}}).encode()
                    with urllib.request.urlopen(urllib.request.Request(origin + "/api/settings", data=change,
                                                 headers=editor_headers, method="PUT"), timeout=5) as edit:
                        assert edit.status == 200
                    with page.expect_response(lambda response: response.url == origin + "/api/settings"
                                              and response.request.method == "PUT") as stale_edit:
                        page.locator("#saveZones").click()
                    assert stale_edit.value.status == 412
                    expect(page.locator("#zoneError")).to_be_visible()
                    expect(page.locator("#zoneName")).to_have_value("Draft should survive conflict")
                    current = json.loads(settings_path.read_text())
                    assert current["yellow_line"]["threshold_n_sec"] == threshold + 1
                    assert next(z for z in current["zones"] if z["id"] == new_zone["id"])["name"] == malicious_name
                    assert any(zone.get("threshold_n_sec") == 17 for zone in json.loads(settings_path.read_text())["zones"])
                    page.locator("#closeZones").click()
                    checks.append("real_frame_zone_save_preserves_other_cameras_and_rejects_stale_edits")

                    page.locator('[data-edit-zones="CAM-Y"]').click()
                    canvas = page.locator("#zoneCanvas")
                    expect(canvas).to_be_visible()
                    page.locator("#newYellowLine").click()
                    page.locator("#zoneStopThreshold").fill("23")
                    for x, y in ((.25, .42), (.72, .42)):
                        if not page.locator("#zoneCoordinates").evaluate("(details) => details.open"):
                            page.locator("#zoneCoordinates summary").click()
                        page.locator("#zoneX").fill(str(x))
                        page.locator("#zoneY").fill(str(y))
                        page.locator("#addZonePoint").click()
                    bounds = canvas.bounding_box()
                    page.mouse.move(bounds["x"] + bounds["width"]*.72, bounds["y"] + bounds["height"]*.42)
                    page.mouse.down()
                    page.mouse.move(bounds["x"] + bounds["width"]*.79, bounds["y"] + bounds["height"]*.58, steps=8)
                    page.mouse.up()
                    with page.expect_response(lambda response: response.url == origin + "/api/settings"
                                              and response.request.method == "PUT") as saved_line:
                        page.locator("#saveZones").click()
                    assert saved_line.value.status == 200
                    line = next(z for z in json.loads(settings_path.read_text())["zones"] if z["id"].startswith("line-"))
                    assert line["kind"] == "forbidden" and line["camera_id"] == "CAM-Y"
                    assert len(line["polygon"]) == 4 and max(y for _, y in line["polygon"]) > .58
                    page.locator("#closeZones").click()
                    page.locator('[data-edit-zones="CAM-Y"]').click()
                    page.locator("#zoneSelect").select_option(line["id"])
                    expect(page.locator("#zoneStopThreshold")).to_have_value("23")
                    page.locator("#deleteZone").click()
                    page.locator("#undoZonePoint").click()
                    expect(page.locator("#zoneSelect")).to_have_value(line["id"])
                    page.locator("#restorePreviousZones").click()
                    expect(page.locator("#zoneHint")).to_contain_text("Предыдущая версия загружена")
                    expect(page.locator(f'#zoneSelect option[value="{line["id"]}"]')).to_have_count(0)
                    assert any(item["id"] == line["id"] for item in json.loads(settings_path.read_text())["zones"])
                    page.locator("#resetZoneDraft").click()
                    expect(page.locator(f'#zoneSelect option[value="{line["id"]}"]')).to_have_count(1)
                    page.locator("#closeZones").click()
                    checks.append("yellow_line_endpoint_moves_and_saved_band_reloads_as_camera_analysis_zone")

                    page.locator("#tab-settings").click()
                    page.locator('[data-edit-camera="CAM-Y"]').click()
                    page.locator('[data-camera-editor-pane="analysis"]').click()
                    policy = page.locator("#cameraYellowPolicy")
                    expect(policy).to_be_visible()
                    policy.locator("#cameraPolicy-threshold_n_sec").fill("75")
                    policy.locator("#cameraPolicy-cure_sec").fill("")
                    policy.get_by_role("button", name="Сохранить пороги камеры").click()
                    expect(policy).to_contain_text("Пороги сохранены")
                    saved = json.loads(settings_path.read_text())
                    assert next(item for item in saved["cameras"] if item["id"] == "CAM-Y")["yellow_policy"] == {"threshold_n_sec": 75}
                    page.locator("#tab-yellow").click()
                    checks.append("admin_saves_individual_stop_threshold_while_inheriting_grace_period")

                    page.locator('[data-edit-zones="CAM-Z"]').click()
                    expect(page.locator("#zoneError")).to_be_visible()
                    expect(page.locator("#zoneCanvas")).to_be_hidden()
                    expect(page.locator("#saveZones")).to_be_disabled()
                    expect(page.locator("#newZone")).to_be_disabled()
                    page.locator("#closeZones").click()
                    checks.append("missing_camera_frame_never_enables_fake_zone_editing")

                    page.locator("#tab-parking").click()
                    page.locator("#statusFilter").select_option("review")
                    page.locator("#applyFilters").click()
                    expect(page.locator("#journalBody tr[data-record-id]")).to_have_count(1)
                    expect(page.locator("#journalBody")).to_contain_text("Не начислено")
                    expect(page.locator("#journalBody")).to_contain_text("Не установлена")
                    page.locator("#statusFilter").select_option("open")
                    page.locator("#applyFilters").click()
                    expect(page.locator('#journalBody tr[data-record-id="2"]')).to_contain_text("На парковке")
                    checks.append("open_and_ambiguous_parking_do_not_display_a_fictitious_fee")

                    context.route("**/api/system", lambda route: route.abort())
                    page.locator("#refreshButton").click()
                    expect(page.locator("#workerSummary")).to_contain_text("неизвестно")
                    expect(page.locator("#journalBody tr[data-record-id]")).to_have_count(1)
                    context.unroute("**/api/system")
                    page.set_viewport_size({"width": 390, "height": 844})
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
                    if screenshots:
                        screenshots.mkdir(parents=True, exist_ok=True)
                        page.screenshot(path=str(screenshots / "release-mobile.png"), full_page=True)
                    checks.append("monitoring_failure_is_explicit_and_mobile_layout_fits")
                    page.locator("#logoutButton").click()
                    page.locator("#username").fill("inspector")
                    page.locator("#password").fill(env["ULYTAU_INSPECTOR_PW"])
                    page.locator("#loginButton").click()
                    expect(page.locator("#dashboard")).to_be_visible()
                    page.locator("#tab-yellow").click()
                    expect(page.locator("[data-edit-zones]")).to_have_count(0)
                    page.locator('button[data-open-record="3"]').click()
                    expect(page.locator("#recordBody")).to_contain_text("Требует проверки")
                    expect(page.locator("#dismissRecord")).to_have_count(0)
                    checks.append("inspector_has_no_configuration_or_legacy_operator_controls")
                    assert not errors, errors

                    shared = browser.new_page(viewport={"width": 390, "height": 844}, accept_downloads=True)
                    allowed = {"/api/settings", "/api/login", "/api/violations/2",
                               "/api/violations/2/evidence/detected", "/api/violations/2/evidence/fixed",
                               "/api/violations/2/card.pdf"}
                    requested = []

                    def scoped_api(route):
                        path = route.request.url.split(origin, 1)[1].split("?", 1)[0]
                        requested.append(path)
                        if path == "/api/settings" or path not in allowed:
                            route.fulfill(status=404)
                        else:
                            route.continue_()

                    shared.route(origin + "/api/**", scoped_api)
                    shared.goto(origin + "/#/violations/2")
                    shared.locator("#username").fill("operator")
                    shared.locator("#password").fill(env["ULYTAU_OPERATOR_PW"])
                    shared.locator("#loginButton").click()
                    expect(shared.locator("#recordBody")).to_contain_text("Зафиксировано")
                    expect(shared.locator("#recordBody .evidence img")).to_have_count(2)
                    expect(shared.locator("#dashboard")).to_be_hidden()
                    shared.locator("#closeCardButton").click()
                    shared.locator("#reopenSharedCard").click()
                    expect(shared.locator("#recordTitle")).to_have_text("Карточка №2")
                    with shared.expect_download() as pdf:
                        shared.get_by_role("button", name="Скачать карточку PDF").click()
                    assert pdf.value.path().read_bytes().startswith(b"%PDF-")
                    assert set(requested) <= allowed
                    checks.append("restricted_card_link_opens_evidence_and_pdf_without_dashboard_requests")

                    feedback_page = browser.new_page()
                    feedback_page.goto(origin + "/")
                    feedback_page.locator("#username").fill("operator")
                    feedback_page.locator("#password").fill(env["ULYTAU_OPERATOR_PW"])
                    feedback_page.locator("#loginButton").click()
                    feedback_page.locator("#assistantToggle").click()
                    feedback_page.locator("#assistantQuestion").fill("Открой карту")
                    feedback_page.locator("#assistantQuestion").press("Enter")
                    expect(feedback_page.locator("#regionalMapHost")).to_be_visible()
                    expect(feedback_page.locator("#assistantPanel")).to_be_visible()
                    turn = feedback_page.locator(".assistant-turn").last
                    turn.get_by_text("Оценить ответ", exact=True).click()
                    turn.get_by_role("button", name="Помогло", exact=True).click()
                    expect(turn).to_contain_text("Оценка сохранена.")
                    checks.append("assistant_feedback_submitted_from_operator_workspace")
                    browser.close()
            except Exception:
                log.seek(0)
                print(log.read().decode("utf-8", errors="replace"), file=sys.stderr)
                raise
            finally:
                try:
                    server.send_signal(signal.CTRL_BREAK_EVENT if os.name == 'nt' else signal.SIGTERM)
                    server.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    server.kill()
                    server.wait()
    print(json.dumps({"result": "passed", "checks": checks, "cv_models_tested": False,
                      "external_notifications_sent": False}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chromium", help="Known working Chromium executable")
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    run(args.chromium, args.screenshots)
