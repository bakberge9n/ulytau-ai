"""Browser smoke check against a real local API and disposable synthetic data.

Install requirements-dev.txt and Playwright separately. This does not run CV,
contact cameras, or send notifications. Screenshots are optional test output.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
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
    with tempfile.TemporaryDirectory(prefix="ulytau-ui-") as directory:
        work = Path(directory)
        frames = work / "frames"
        frames.mkdir()
        cfg = json.loads((ROOT / "backend/tests/fixtures/synthetic_settings.json").read_text(encoding="utf-8"))
        cfg["notifications"] = {"telegram_enabled": False, "email_enabled": False}
        cfg["cameras"].append({"id": "CAM-TEST-02", "address": "Synthetic test camera",
                               "role": "yellow_line", "fps_process": 5})
        (work / "settings.json").write_text(json.dumps(cfg), encoding="utf-8")
        env = dict(os.environ, ULYTAU_ENV="development", ULYTAU_DB=str(work / "test.sqlite3"),
                   ULYTAU_CONFIG=str(work / "settings.json"), ULYTAU_FRAMES=str(frames),
                   ULYTAU_RUNTIME=str(work / "runtime"),
                   ULYTAU_SECRET="synthetic-browser-test-secret-not-for-deployment",
                   ULYTAU_OPERATOR_PW="browser-test-password", TELEGRAM_BOT_TOKEN="",
                   TELEGRAM_CHAT_ID="", SMTP_PASSWORD="", PYTHONIOENCODING="utf-8")
        with socket.socket() as available:
            available.bind(("127.0.0.1", 0))
            port = available.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        with (work / "server.log").open("w+b") as log:
            server = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "backend.app.main:app", "--host", "127.0.0.1",
                 "--port", str(port)], cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0))
            try:
                for _ in range(100):
                    try:
                        with urllib.request.urlopen(origin + "/api/health", timeout=1):
                            break
                    except OSError:
                        if server.poll() is not None:
                            raise RuntimeError("Test API exited before becoming ready")
                        time.sleep(0.1)
                else:
                    raise RuntimeError("Test API did not become ready")
                with sync_playwright() as p:
                    launch = {"headless": True}
                    if chromium:
                        launch["executable_path"] = chromium
                    browser = p.chromium.launch(**launch)
                    context = browser.new_context(viewport={"width": 1440, "height": 1000},
                                                  timezone_id="Asia/Qyzylorda")
                    # Only our local API is reachable during this check.
                    context.route("**/*", lambda route: route.continue_()
                                  if route.request.url.startswith(origin + "/") else route.abort())
                    page = context.new_page()
                    errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.goto(origin)
                    expect(page.locator("#username")).to_have_value("")
                    page.locator("#username").fill("operator")
                    page.locator("#password").fill("неверный пароль")
                    page.locator("#loginButton").click()
                    expect(page.locator("#loginError")).to_be_visible()
                    page.locator("#password").fill("browser-test-password")
                    page.locator("#loginButton").click()
                    expect(page.locator("#operatorOverview .overview-metrics button").first).to_be_visible()
                    page.locator("#tab-yellow").click()
                    expect(page.locator('#journalCard[data-state="empty"]')).to_be_visible()
                    page.wait_for_timeout(5500)  # One full polling interval must stay empty.
                    expect(page.locator("#journalBody tr[data-record-id]")).to_have_count(0)
                    checks.append("server_login_and_no_synthetic_events")

                    frame = np.full((180, 320, 3), (35, 45, 55), dtype=np.uint8)
                    cv2.putText(frame, "SYNTHETIC UI TEST", (15, 80), cv2.FONT_HERSHEY_SIMPLEX,
                                0.7, (255, 255, 255), 1)
                    image_path = frames / "test-detected.jpg"
                    assert cv2.imwrite(str(image_path), frame)
                    start = int(time.time() // 60 * 60) - 3600
                    with closing(sqlite3.connect(work / "test.sqlite3")) as connection, connection:
                        sql = ("INSERT INTO violations (plate,plate_valid,conf,gate,status,camera_id,"
                               "zone,address,detected_t,fixed_t,shot_detect,hour,created_at) "
                               "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)")
                        connection.execute(sql, ("689 BAK 20", 1, 0.93, "auto", "fixed", "CAM-01",
                            "Synthetic test zone", '<img src=x onerror="window.uiInjected=1">',
                            start, start + 60, str(image_path), int(start // 3600) % 24, start))
                        connection.execute(sql, ("689 BAK 99", 0, 0.95, "defer", "detected", "CAM-TEST-02",
                            "Synthetic second zone", "Synthetic test address", start + 600,
                            None, None, int((start + 600) // 3600) % 24, start + 600))
                        connection.execute("INSERT INTO zone_visits(camera_id,zone_id,zone,first_seen_t,departed_t,"
                                           "state,plate,plate_valid,shot_in) VALUES(?,?,?,?,?,?,?,?,?)",
                                           ('CAM-01','demo','Test visit area',start,start+10,'departed',
                                            '689 BAK 20',1,str(image_path)))
                    # The next polling cycle must discover real database rows without a button click.
                    expect(page.locator("#journalBody tr[data-record-id]")).to_have_count(2, timeout=12000)
                    checks.append("polling_reads_inserted_database_records")
                    expect(page.locator('#journalBody tr[data-record-id="2"] .plate')).to_have_text("689 BAK 99")
                    expect(page.locator('#journalBody tr[data-record-id="2"]')).to_contain_text("Не подтверждён")
                    expect(page.locator("#cameraAnalytics")).to_contain_text("CAM-01")
                    expect(page.locator("#violationAlertList button")).to_have_count(1)
                    expect(page.locator('#violationUnread')).to_have_text('Непрочитано в ленте: 1')
                    page.locator('button[data-violation-alert="1"]').click()
                    expect(page.locator('#violationUnread')).to_have_text('Непрочитано в ленте: 0')
                    expect(page.locator("#evidence-detected")).to_be_visible()
                    expect(page.locator('figure[data-evidence="fixed"] .placeholder[data-state="missing"]')).to_be_visible()
                    expect(page.locator("#recordBody")).to_contain_text('<img src=x onerror="window.uiInjected=1">')
                    assert page.evaluate("window.uiInjected === undefined")
                    expect(page.locator("#evidence-detected")).to_have_js_property("naturalWidth", 320)
                    with page.expect_download() as downloaded:
                        page.get_by_role("button", name="Скачать карточку PDF").click()
                    card = downloaded.value
                    assert card.suggested_filename == "violation-1.pdf"
                    assert card.path().read_bytes().startswith(b"%PDF-")
                    checks.append("operator_alert_and_single_card_pdf")
                    if screenshots:
                        screenshots.mkdir(parents=True, exist_ok=True)
                        page.screenshot(path=str(screenshots / "live-card.png"), full_page=True)
                    page.locator("#closeCardButton").click()
                    checks.append("database_record_evidence_and_safe_text_rendering")
                    page.locator("#visitArchive summary").click()
                    expect(page.locator("#visitRows")).to_contain_text("Без карточки нарушения")
                    expect(page.locator("#visitRows")).to_contain_text("Test visit area")
                    with page.expect_download() as visit_photo:
                        page.locator("#visitRows").get_by_role("button", name="Первый").click()
                    assert visit_photo.value.path().read_bytes() == image_path.read_bytes()
                    page.locator("#visitArchive summary").click()
                    checks.append("visit_archive_shows_non_violation_and_downloads_protected_jpeg")

                    page.locator("#cameraFilter").select_option("CAM-01")
                    page.locator("#applyFilters").click()
                    expect(page.locator("#journalBody tr[data-record-id]")).to_have_count(1)
                    expect(page.locator('#journalBody tr[data-record-id="1"]')).to_be_visible()
                    page.locator("#resetFilters").click()
                    expect(page.locator("#journalBody tr[data-record-id]")).to_have_count(2)
                    zone = timezone(timedelta(hours=5))
                    page.locator("#fromTime").fill(datetime.fromtimestamp(start + 300, zone).strftime("%Y-%m-%dT%H:%M"))
                    page.locator("#toTime").fill(datetime.fromtimestamp(start + 900, zone).strftime("%Y-%m-%dT%H:%M"))
                    page.locator("#applyFilters").click()
                    expect(page.locator("#journalBody tr[data-record-id]")).to_have_count(1)
                    expect(page.locator('#journalBody tr[data-record-id="2"]')).to_be_visible()
                    page.locator("#resetFilters").click()
                    expect(page.locator("#journalBody tr[data-record-id]")).to_have_count(2)
                    checks.append("camera_and_local_time_filters")

                    if screenshots:
                        page.screenshot(path=str(screenshots / "live-desktop.png"), full_page=True)
                    page.set_viewport_size({"width": 390, "height": 844})
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
                    if screenshots:
                        page.screenshot(path=str(screenshots / "live-mobile.png"), full_page=True)
                    checks.append("mobile_layout_without_page_overflow")

                    expect(page.locator("#hourBars .hour-column")).to_have_count(24)
                    context.route("**/api/violations?*", lambda route: route.abort())
                    page.locator("#fromTime").fill(datetime.fromtimestamp(start + 1200, zone).strftime("%Y-%m-%dT%H:%M"))
                    page.locator("#applyFilters").click()
                    expect(page.locator("#requestError")).to_be_visible()
                    expect(page.locator("#connectionStatus")).to_contain_text("ошибка")
                    expect(page.locator("#hourBars .hour-column")).to_have_count(0)
                    expect(page.locator("#hourlyNote")).to_contain_text("ещё не загружены")
                    expect(page.locator("#stats .stat-value")).to_have_text(["—", "—", "—", "—"])
                    checks.append("failed_filter_change_does_not_show_previous_hourly_data")
                    assert "seedHistory" not in page.content()
                    context.unroute("**/api/violations?*")
                    context.route("**/api/analytics?*", lambda route: route.fulfill(
                        status=401, content_type="application/json", body='{"detail":"Test expired session"}'))
                    page.locator("#refreshButton").click()
                    expect(page.locator("#loginScreen")).to_be_visible()
                    expect(page.locator("#dashboard")).to_be_hidden()
                    checks.append("api_failure_and_session_expiry_without_demo_fallback")

                    context.unroute("**/api/analytics?*")
                    context.route("**/api/settings", lambda route: route.fulfill(
                        status=503, content_type="application/json", body='{"detail":"Test unavailable configuration"}'))
                    page.locator("#password").fill("browser-test-password")
                    page.locator("#loginButton").click()
                    expect(page.locator("#connectionStatus")).to_contain_text("доступен")
                    expect(page.locator("#cameraList")).to_contain_text("Конфигурация недоступна")
                    expect(page.locator("#cameraCount")).to_have_text("—")
                    expect(page.locator("#cameraFilter")).to_be_disabled()
                    expect(page.locator("#settingsSummary dd")).to_have_text("Недоступны")
                    page.locator("#tab-parking").click()
                    expect(page.locator("#pageTitle")).to_have_text("Парковки")
                    expect(page.locator("#cameraList")).to_contain_text("Конфигурация недоступна")
                    expect(page.locator("#cameraCount")).to_have_text("—")
                    expect(page.locator("#cameraFilter")).to_be_disabled()
                    expect(page.locator("#settingsSummary dd")).to_have_text("Недоступны")
                    checks.append("unavailable_configuration_stays_unknown_after_module_switch")
                    page.locator('#tab-yellow').click()
                    page.locator('#resetFilters').click()
                    with closing(sqlite3.connect(work / 'test.sqlite3')) as connection, connection:
                        connection.executemany(sql, [(
                            'PAGING', 0, 0.2, 'reject', 'detected', 'CAM-01', 'Test zone', '',
                            start + 900, None, None, 0, start + 900,
                        )] * 51)
                    page.locator('#plateFilter').fill('PAGING')
                    page.locator('#applyFilters').click()
                    expect(page.locator('#journalBody tr[data-record-id]')).to_have_count(50)
                    page.locator('#journalNext').click()
                    expect(page.locator('#journalPageLabel')).to_have_text('Страница 2')
                    expect(page.locator('#journalBody tr[data-record-id]')).to_have_count(1)
                    page.locator('#journalPrevious').click()
                    expect(page.locator('#journalBody tr[data-record-id]')).to_have_count(50)
                    checks.append('journal_cursor_navigation_keeps_applied_filter')
                    page.locator('#journalBody [data-open-record]').first.click()
                    expect(page.locator('#recordDialog')).to_be_visible()
                    page.locator('#closeCardButton').click()
                    page.locator('#logoutButton').click()
                    expect(page.locator('#plateFilter')).to_have_value('')
                    expect(page.locator('#journalPager')).to_be_hidden()
                    checks.append('manual_logout_clears_search_and_page_state')
                    assert not errors, errors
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
    parser.add_argument("--chromium", help="Optional path to a known working Chromium executable")
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    run(args.chromium, args.screenshots)
