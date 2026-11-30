"""Exercise real decoding and the watchdog on an isolated loopback MJPEG source."""
from __future__ import annotations

import argparse
from contextlib import ExitStack, closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import URLError
from urllib.request import Request, urlopen

from PIL import Image, ImageDraw
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
CAMERA_ID = "TEST-VIDEO"


@contextmanager
def test_camera():
    with BytesIO() as buffer:
        frame = Image.new("RGB", (640, 360), "#123247")
        painter = ImageDraw.Draw(frame)
        painter.rectangle((220, 165, 430, 267), outline="#ffc544", width=6)
        painter.text((20, 25), "TEST PATTERN - LOOPBACK SOURCE", fill="white")
        frame.save(buffer, "JPEG")
        jpeg = buffer.getvalue()
    available = threading.Event()
    available.set()

    class VideoHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            if self.path != "/video" or not available.is_set():
                self.send_error(503 if self.path == "/video" else 404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace;boundary=frame")
            self.end_headers()
            header = b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: " + str(len(jpeg)).encode() + b"\r\n\r\n"
            try:
                while available.is_set():
                    self.wfile.write(header + jpeg + b"\r\n")
                    self.wfile.flush()
                    time.sleep(.10)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    with ThreadingHTTPServer(("127.0.0.1", 0), VideoHandler) as http:
        http.daemon_threads = True
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            yield available, f"http://127.0.0.1:{http.server_port}/video"
        finally:
            available.clear()
            http.shutdown()
            thread.join(timeout=2)


def stop(process):
    if process.poll() is not None:
        return
    if os.name == "nt":
        process.send_signal(signal.CTRL_BREAK_EVENT)
    else:
        process.terminate()
    try:
        process.wait(timeout=12)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def wait_until(predicate, timeout, description):
    expires = time.monotonic() + timeout
    while time.monotonic() < expires:
        try:
            value = predicate()
            if value:
                return value
        except URLError:
            pass
        time.sleep(.2)
    raise RuntimeError("Deadline expired: " + description)


def run(chromium, artifacts):
    trace = []
    start = time.monotonic()
    def mark(event, **fields):
        record = {"event": event, "elapsed_sec": round(time.monotonic() - start, 2), **fields}
        trace.append(record)
        print(json.dumps(record, ensure_ascii=False), flush=True)

    if artifacts:
        artifacts.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="ulytau-layered-recovery-") as folder, ExitStack() as resources:
        data = Path(folder)
        incoming, source = resources.enter_context(test_camera())
        config = json.loads((ROOT / "scripts/instance.example.json").read_text(encoding="utf-8"))
        config["cameras"] = [{"id": CAMERA_ID, "address": "Жезқазған · условная точка стенда",
                              "role": "yellow_line", "fps_process": 5, "enabled": True,
                              "monitoring_enabled": True, "stream_url": source,
                              "latitude": 47.79411, "longitude": 67.70628}]
        config["monitoring"] = {"enabled": True, "stale_after_sec": 30,
            "failure_after_sec": 15, "startup_grace_sec": 180, "recovery_after_sec": 10}
        path = data / "settings.json"
        path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        db_path = data / "test.db"
        password = "local-test-role-password-never-use"
        env = dict(os.environ, ULYTAU_ENV="production", ULYTAU_CONFIG=str(path),
                   ULYTAU_DB=str(db_path), ULYTAU_FRAMES=str(data / "frames"),
                   ULYTAU_RUNTIME=str(data / "runtime"), ULYTAU_SECRET="isolated-watchdog-test-only-identity-secret",
                   ULYTAU_OPERATOR_PW=password, ULYTAU_ADMIN_PW="isolated-watchdog-test-admin-only",
                   ULYTAU_INSPECTOR_PW="isolated-watchdog-test-inspector-only",
                   ULYTAU_PUBLIC_URL="http://127.0.0.1", TELEGRAM_BOT_TOKEN="", TELEGRAM_CHAT_ID="",
                   GMAIL_USERNAME="", GMAIL_APP_PASSWORD="", SMTP_PASSWORD="", WHATSAPP_ACCESS_TOKEN="")
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"

        def launch(name, *args):
            log = resources.enter_context((data / f"{name}.log").open("ab"))
            process = subprocess.Popen([sys.executable, "-m", *args], cwd=ROOT, env=env,
                                       creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
                                       stdout=log, stderr=subprocess.STDOUT)
            resources.callback(stop, process)
            return process

        def launch_worker():
            return launch("preview", "backend.worker", "--camera", CAMERA_ID, "--preview-only", "--require-live-source")

        def api(path, token=None, body=None):
            hdr = {"Authorization": f"Bearer {token}"} if token else {}
            if body is not None:
                hdr["Content-Type"] = "application/json"
            with urlopen(Request(origin + path, data=json.dumps(body).encode() if body else None,
                                 headers=hdr), timeout=3) as response:
                return json.load(response)

        launch("api", "uvicorn", "backend.app.main:app", "--host", "127.0.0.1", "--port", str(port))
        wait_until(lambda: api("/api/health"), 15, "local API readiness")
        token = api("/api/login", body={"username": "operator", "password": password})["token"]
        def health():
            return api("/api/map/cameras", token)["items"][0]["health"]
        def state(expected):
            actual = health()
            return actual if actual["state"] == expected else None
        def incidents():
            return api("/api/camera-incidents", token)["items"]

        monitor = launch("monitor", "backend.monitor")
        worker = launch_worker()
        wait_until(lambda: state("healthy"), 40, "first stable decoded frames")
        mark("first_decoded_frames")
        stop(worker)
        wait_until(lambda: state("unknown"), 17, "worker stop is an unknown observation")
        assert not incidents()
        mark("stopped_worker_unknown_without_incident")
        worker = launch_worker()
        wait_until(lambda: state("healthy"), 40, "restarted worker receives stable decoded frames")

        playwright = resources.enter_context(sync_playwright())
        browser = playwright.chromium.launch(executable_path=chromium, headless=True)
        resources.callback(browser.close)
        page = browser.new_page(viewport={"width": 1440, "height": 940}, timezone_id="Asia/Qyzylorda")
        page.context.route("**/*", lambda route: route.continue_()
                           if route.request.url.startswith(origin + "/") else route.abort())
        page.goto(origin + "/")
        page.locator("#username").fill("operator")
        page.locator("#password").fill(password)
        page.locator("#loginButton").click()
        page.locator("#tab-cameras").click()
        expect(page.locator("#mapCameraList")).to_contain_text(CAMERA_ID)

        incoming.clear()
        worker.wait(timeout=18)
        offline = wait_until(lambda: state("offline"), 33, "confirmed decoded stream outage")
        first = offline["incident_id"]
        assert len(incidents()) == 1 and incidents()[0]["id"] == first
        assert incidents()[0]["reason"] in {"stream_interrupted", "stale_frame"}
        mark("confirmed_stream_outage", incident=first, reason=incidents()[0]["reason"])
        page.locator("#camerasRefresh").click()
        expect(page.locator(f'#fleetMap [data-map-marker="{CAMERA_ID}"] [data-health="offline"]')).to_have_count(1)
        if artifacts:
            page.locator("#regionalMapHost").screenshot(path=artifacts / "camera-offline.png")
        page.locator(f'#incidentList [data-incident-id="{first}"] button').click()
        expect(page.locator("#fleetDialogBody")).to_contain_text(CAMERA_ID)
        if artifacts:
            page.locator("#fleetDialog").screenshot(path=artifacts / "incident-before-recovery.png")
        page.locator("#closeFleetDialog").click()

        stop(monitor)
        monitor = launch("monitor-restarted", "backend.monitor")
        wait_until(lambda: len(incidents()) == 1 and health()["incident_id"] == first, 10, "persistent incident after restart")
        mark("monitor_restart_same_incident", incident=first)

        incoming.set()
        worker = launch_worker()
        wait_until(lambda: state("recovering"), 17, "first recovery frames")
        assert incidents()[0]["closed_t"] is None
        mark("decoded_recovery_started", incident=first)
        page.locator("#camerasRefresh").click()
        expect(page.locator("#mapCameraList")).to_contain_text("Проверяется восстановление")

        def failed_api(route):
            route.fulfill(status=503, content_type="application/json", body='{"detail":"Synthetic API interruption"}')
        page.context.route("**/api/map/cameras", failed_api)
        page.locator("#camerasRefresh").click()
        expect(page.locator("#mapStatus")).to_contain_text("Данные устарели")
        assert not page.locator('#fleetMap [data-health="offline"]').count()
        page.context.unroute("**/api/map/cameras", failed_api)
        mark("browser_api_interruption_does_not_create_outage")

        wait_until(lambda: state("healthy"), 22, "fresh decoded recovery confirmed")
        row = incidents()[0]
        assert row["id"] == first and row["closed_t"] - row["recovered_t"] >= 10
        assert row["notifications"] == []
        mark("stream_recovered", incident=first)
        page.locator("#camerasRefresh").click()
        expect(page.locator(f'#incidentList [data-incident-id="{first}"]')).to_contain_text("Поток восстановлен")
        if artifacts:
            page.locator("#regionalMapHost").screenshot(path=artifacts / "camera-recovered.png")
            page.locator("#incidentList").screenshot(path=artifacts / "incident-after-recovery.png")

        incoming.clear()
        worker.wait(timeout=18)
        repeated = wait_until(lambda: state("offline"), 33, "independent later outage")
        assert repeated["incident_id"] != first
        rows = incidents()
        assert len(rows) == 2 and rows[0]["closed_t"] is None and rows[1]["closed_t"] is not None
        with closing(sqlite3.connect(db_path)) as db:
            assert db.execute("SELECT count(*) FROM notification_jobs").fetchone()[0] == 0
        mark("later_outage_distinct_incident", incident=repeated["incident_id"], total_incidents=2)
    report = {"result": "passed", "mode": "test pattern via actual MJPEG decoding",
              "detector_tested": False, "external_sends": 0, "trace": trace}
    if artifacts:
        (artifacts / "camera-recovery.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chromium", required=True)
    parser.add_argument("--artifacts", type=Path)
    args = parser.parse_args()
    run(args.chromium, args.artifacts)
