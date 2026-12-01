"""Exercise two isolated browser phone publishers and the real RTSP workers."""
from base64 import b64decode
from contextlib import ExitStack, closing
from hashlib import sha256
import argparse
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
from urllib.request import Request, urlopen

import cv2
import numpy as np
from playwright.sync_api import expect, sync_playwright


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.init_instance import initialize


def port(kind=socket.SOCK_STREAM):
    with closing(socket.socket(socket.AF_INET, kind)) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def stop(proc):
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            proc.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            proc.terminate()
        proc.wait(timeout=12)
    except (OSError, subprocess.TimeoutExpired):
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)


def wait_until(predicate, timeout, explanation):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.4)
    raise AssertionError(explanation)


def run(args):
    work = Path(tempfile.mkdtemp(prefix="ylg-phones-", dir=args.work_directory)).resolve()
    print("Isolated test folder:", work, flush=True)
    http, tls, rtsp, signal_port, udp = [port() for _ in range(4)] + [port(socket.SOCK_DGRAM)]
    assert len({http, tls, rtsp, signal_port}) == 4
    origin = f"https://localhost:{tls}"
    private = initialize(work, origin)
    content = private.read_text(encoding="utf-8")
    roles = dict(line.split("=", 1) for line in content.splitlines() if line.startswith("ULYTAU_OPERATOR_PW="))
    private.write_text(content.replace("ULYTAU_MODELS=models", f"ULYTAU_MODELS={args.models}") + "\n"
                       f"ULYTAU_PHONE_ENABLED=1\nULYTAU_PHONE_WEBRTC_PORT={signal_port}\n"
                       f"ULYTAU_PHONE_RTSP_PORT={rtsp}\n", encoding="utf-8")
    test = json.loads(args.scenarios.read_text(encoding="utf-8"))["synthetic-readable-plate-120-60"]
    assert sha256(args.video.read_bytes()).hexdigest() == test["sha256"]
    fixture = work / "virtual-camera.mp4"
    subprocess.run([str(args.ffmpeg), "-hide_banner", "-loglevel", "error", "-ss", "10", "-i", str(args.video),
                    "-t", "10", "-vf", "fps=10,scale=640:426,drawbox=x=0:y=0:w=45:h=12:color=red:t=fill:enable='mod(n,2)'",
                    "-pix_fmt", "yuv420p", "-an", "-c:v", "libx264", "-preset", "ultrafast", str(fixture)],
                   check=True, timeout=60)
    data = {
        "logLevel": "info", "rtsp": True, "rtspAddress": f"127.0.0.1:{rtsp}", "rtspTransports": ["tcp"],
        "webrtc": True, "webrtcAddress": f"127.0.0.1:{signal_port}",
        "webrtcLocalUDPAddress": f"127.0.0.1:{udp}", "webrtcIPsFromInterfaces": False,
        "webrtcAdditionalHosts": ["127.0.0.1"], "rtmp": False, "hls": False, "srt": False,
        "moq": False, "api": False, "pathDefaults": {"record": False, "overridePublisher": False},
        "paths": {"~^PHONE-[A-Za-z0-9_-]{16}$": {"source": "publisher"}},
    }
    broker_config = work / "mediamtx.json"
    broker_config.write_text(json.dumps(data), encoding="utf-8")
    config_file = work / "Caddyfile"
    config_file.write_text(f"{{\n admin off\n auto_https disable_redirects\n skip_install_trust\n}}\n"
                           f"{origin} {{\n bind 127.0.0.1\n tls internal\n"
                           f" handle /virtual-camera.mp4 {{\n root * \"{work.as_posix()}\"\n file_server\n }}\n"
                           f" handle {{\n reverse_proxy 127.0.0.1:{http}\n }}\n}}\n",
                           encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith(
        ("ULYTAU_", "TELEGRAM_", "SMTP_", "GMAIL_", "WHATSAPP_", "PYTHONPATH", "YOLO_"))}
    env.update(PYTHONUTF8="1", PYTHONUNBUFFERED="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1",
               YOLO_CONFIG_DIR=str(work / "ultralytics"), XDG_DATA_HOME=str(work / "caddy-data"),
               XDG_CONFIG_HOME=str(work / "caddy-config"))
    entry = [ROOT / "scripts/run_service.py", "--env-file", private]
    options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}

    def journal(camera_ids):
        database = work / "data/ulytau.db"
        try:
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
                entries = db.execute("SELECT camera_id,status,shot_detect,shot_fix FROM violations WHERE status='fixed'").fetchall()
        except sqlite3.Error:
            return None
        return entries if set(camera_ids) <= {entry[0] for entry in entries} else None

    def media_session(camera_id, kind):
        db_path = work / "data/ulytau.db"
        with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            return db.execute(
                "SELECT id,upstream FROM phone_media_sessions WHERE camera_id=? AND kind=? AND upstream IS NOT NULL",
                (camera_id, kind)).fetchone()

    def worker(camera_id):
        path = work / "data/runtime" / (sha256(camera_id.encode()).hexdigest() + ".json")
        try:
            result = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return result if result.get("camera_id") == camera_id else {}

    with ExitStack() as resources:
        def launch(label, cmd):
            log = resources.enter_context((work / f"{label}.log").open("wb"))
            proc = subprocess.Popen([str(arg) for arg in cmd], cwd=ROOT, env=env, stdout=log,
                                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, **options)
            resources.callback(stop, proc)
            return proc

        broker = launch("broker", [args.mediamtx, broker_config])
        proxy = launch("proxy", [args.caddy, "run", "--config", config_file, "--adapter", "caddyfile"])
        app = launch("api", [sys.executable, *entry, "api", "--port", str(http)])

        def api_alive():
            if any(proc.poll() is not None for proc in (broker, proxy, app)):
                raise AssertionError("A test service stopped before web startup")
            try:
                with urlopen(f"http://127.0.0.1:{http}/api/health", timeout=2) as response:
                    return response.status == 200
            except OSError:
                return False

        wait_until(api_alive, 30, "API did not start")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=args.chromium, headless=True, args=[
                "--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream",
                "--allow-loopback-in-peer-connection", "--disable-accelerated-video-encode",
                "--disable-features=WebRtcHideLocalIpsWithMdns",
                "--disable-background-timer-throttling", "--disable-renderer-backgrounding",
                "--disable-backgrounding-occluded-windows",
            ])
            try:
                operator_context = browser.new_context(ignore_https_errors=True)
                page = operator_context.new_page()
                page.goto(origin + "/", timeout=30000)
                page.locator("#username").fill("operator")
                page.locator("#password").fill(roles["ULYTAU_OPERATOR_PW"])
                page.locator("#loginButton").click()
                page.locator("#tab-cameras").click()
                page.locator("#openPhoneCameras").click()
                dialog = page.locator(".phone-console")
                ids, phones = [], []
                for index in (1, 2):
                    camera_name = "Тестовый телефон " + str(index)
                    dialog.locator('[name="name"]').fill(camera_name)
                    with page.expect_response(lambda response: response.url.endswith("/api/phone-cameras/invitations")) as event:
                        dialog.get_by_role("button", name="Выдать QR-код").click()
                    response = event.value
                    assert response.status == 201, response.text()
                    invitation = response.json()
                    raw = b64decode(invitation["qr"].split(",")[1])
                    image = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
                    decoded, *_ = cv2.QRCodeDetector().detectAndDecode(image)
                    assert decoded == invitation["url"]
                    ids.append(invitation["camera_id"])
                    phone_context = browser.new_context(ignore_https_errors=True, viewport={"width": 390, "height": 844},
                                                        permissions=["camera"])
                    marker_color = "red" if index == 1 else "blue"
                    phone_context.add_init_script(script=("""(marker => {
                      let phase = 0;
                      const media = navigator.mediaDevices;
                      if (!media) return;
                      media.getUserMedia = async options => {
                        if (options.audio !== false) throw new Error('Unexpected audio request');
                        const source = document.createElement('video');
                        source.src = '/virtual-camera.mp4';
                        source.loop = source.muted = source.playsInline = true;
                        await source.play();
                        const canvas = document.createElement('canvas');
                        canvas.width = 640; canvas.height = 426;
                        const drawing = canvas.getContext('2d');
                        const timer = setInterval(() => {
                          drawing.drawImage(source, 0, 0, 640, 426);
                          drawing.fillStyle = ++phase % 2 ? 'white' : 'black';
                          drawing.fillRect(9, 9, 10, 10);
                          drawing.fillStyle = marker;
                          drawing.fillRect(65, 4, 26, 24);
                        }, 90);
                        addEventListener('pagehide', () => {clearInterval(timer); source.pause();});
                        return canvas.captureStream(15);
                      };
                    })(""" + json.dumps(marker_color) + ");"))
                    phone = phone_context.new_page()
                    phones.append(phone)
                    phone.goto(decoded)
                    phone.locator("#phone-permission").click()
                    with phone.expect_response(lambda result: result.url.endswith("/whip") and result.request.method == "POST",
                                               timeout=30000) as publish:
                        phone.locator("#phone-start").click()
                    assert publish.value.status == 201, publish.value.text()
                    expect(phone.locator("#phone-status")).to_contain_text("LIVE", timeout=25000)
                print("Both QR codes decoded and both phone WebRTC publishers are connected", flush=True)
                settings = work / "config/settings.json"
                raw = json.loads(settings.read_bytes())
                raw["zones"] = [{"id": "ZONE-" + str(index), "camera_id": cid, "kind": "forbidden",
                                 "name": "Replay test zone", "polygon": test["zone"]} for index, cid in enumerate(ids)]
                raw["cameras"] = [camera for camera in raw["cameras"] if camera["id"] in ids]
                raw["yellow_line"].update(threshold_n_sec=3, cure_sec=3)
                for camera in raw["cameras"]:
                    camera["fps_process"] = 1
                assert not any(raw["notifications"].values())
                settings.write_text(json.dumps(raw), encoding="utf-8")
                fleet = launch("workers", [args.cv_python, *entry, "fleet", "--max-workers", "2"])
                dialog.get_by_role("button", name="Обновить список").click()
                expect(dialog.locator(".phone-stream")).to_have_count(2)
                dialog.get_by_role("button", name="Все потоки").click()
                expect(dialog.locator(".phone-stream p").filter(has_text="LIVE")).to_have_count(2, timeout=30000)
                # Authentication is required even with a valid camera ID.
                nobody = browser.new_context(ignore_https_errors=True)
                denied = nobody.request.post(origin + f"/api/phone-cameras/{ids[0]}/whep",
                                             data="v=0", headers={"Content-Type": "application/sdp"})
                assert denied.status == 401
                print("Both protected previews play; anonymous viewer denied", flush=True)
                rows = wait_until(lambda: journal(ids), 150, "No fixed event from both real workers")
                assert fleet.poll() is None
                evidence = {}
                for cid, status, before, after in rows:
                    if cid not in ids:
                        continue
                    assert status == "fixed" and before != after
                    shots = []
                    for value in (before, after):
                        path = Path(value)
                        if not path.is_absolute():
                            path = work / path
                        assert path.resolve().is_relative_to(work / "data/frames")
                        jpeg = path.read_bytes()
                        image = cv2.imdecode(np.frombuffer(jpeg, np.uint8), 1)
                        assert jpeg.startswith(b"\xff\xd8") and image is not None
                        height, width = image.shape[:2]
                        # WebRTC may negotiate a smaller frame under load.
                        top, bottom = round(8 * height / 426), round(22 * height / 426)
                        left, right = round(70 * width / 640), round(84 * width / 640)
                        color = image[top:bottom, left:right].mean(axis=(0, 1))
                        channel = 2 if cid == ids[0] else 0
                        assert color[channel] > 130 and color[channel] > max(color[index] for index in range(3)
                                                                             if index != channel) + 80, color
                        shots.append(sha256(jpeg).hexdigest())
                    evidence.setdefault(cid, shots)
                assert set(evidence) == set(ids)
                displayed = []
                for cid in ids:
                    table = page.evaluate("""async id => (await request('/api/violations?camera_id=' +
                      encodeURIComponent(id) + '&limit=100')).json()""", cid)
                    assert table and all(row["camera_id"] == cid for row in table)
                    displayed.append(len(table))
                initial_publish = media_session(ids[0], "whip")
                initial_view = media_session(ids[0], "whep")
                continuing_view = media_session(ids[1], "whep")
                assert initial_publish and initial_view and continuing_view
                before_loss = worker(ids[0]).get("stream_observed_since")
                assert before_loss
                first_video = dialog.locator(".phone-stream").nth(0).locator("video")
                second_video = dialog.locator(".phone-stream").nth(1).locator("video")
                continuing_time = second_video.evaluate("video => video.currentTime")
                phones[0].context.set_offline(True)
                expect(phones[0].locator("#phone-status")).to_contain_text("Нет сети")
                # Model a media-path loss as well as the phone's HTTP outage. Only
                # this isolated test's own upstream session is deliberately closed.
                with urlopen(Request(f"http://127.0.0.1:{signal_port}{initial_publish[1]}",
                                     method="DELETE"), timeout=5) as removed:
                    assert removed.status in (200, 204)
                expect(dialog.locator(".phone-stream").nth(0).locator("p")).to_contain_text(
                    "Переподключаем", timeout=18000)
                with phones[0].expect_response(lambda result: result.url.endswith("/whip")
                                               and result.request.method == "POST" and result.status == 201,
                                               timeout=30000):
                    phones[0].context.set_offline(False)
                expect(phones[0].locator("#phone-status")).to_contain_text("LIVE", timeout=25000)
                expect(dialog.locator(".phone-stream").nth(0).locator("p")).to_contain_text("LIVE", timeout=30000)
                assert media_session(ids[0], "whip") != initial_publish
                assert media_session(ids[0], "whep") != initial_view
                assert media_session(ids[1], "whep") == continuing_view
                assert second_video.evaluate("video => video.currentTime") > continuing_time + 1
                assert first_video.evaluate("video => video.readyState") >= 2
                def resumed_worker():
                    info = worker(ids[0])
                    return (info.get("state") == "running" and info.get("frames", 0) >= 2
                            and (info.get("stream_observed_since") or 0) > before_loss)

                wait_until(resumed_worker, 65, "First worker did not observe fresh frames after reconnection")
                revoke = page.evaluate("""async id => (await request('/api/phone-cameras/' +
                    encodeURIComponent(id) + '/connection', {method: 'DELETE'})).status""", ids[0])
                assert revoke == 204
                expect(phones[0].locator("#phone-status")).to_contain_text("отозвано", timeout=25000)
                assert media_session(ids[0], "whip") is None and media_session(ids[0], "whep") is None
                expect(phones[1].locator("#phone-status")).to_contain_text("LIVE")
                second = dialog.locator(".phone-stream").nth(1)
                expect(second.locator("p")).to_contain_text("LIVE")
                video_time = second.locator("video").evaluate("video => video.currentTime")
                page.wait_for_function("""time => document.querySelectorAll('.phone-stream video')[1].currentTime
                                       > time + 0.4""", arg=video_time, timeout=10000)
                second.get_by_role("button", name="Журнал камеры").click()
                expect(page.locator("#cameraFilter")).to_have_value(ids[1])
                proof = {"browser": "Edge, two browser-injected virtual cameras from marked synthetic recording",
                         "https": "localhost through Caddy",
                         "local_ca_certificate_bypassed_in_client": True, "rtsp": "loopback TCP",
                         "configured_test_seconds": [3, 3], "camera_count": len(ids), "journal_counts": displayed,
                         "frames_per_camera": [len(value) for value in evidence.values()],
                         "camera_marks_identify_their_own_jpeg": True,
                         "both_qr_codes_decoded": True, "both_protected_views": True, "anonymous_view_status": denied.status,
                         "journal_ui_selected_second_camera": True,
                         "first_recovered_publication_and_view": True,
                         "first_worker_observed_fresh_frames_after_reconnect": True,
                         "second_view_session_survived": True,
                         "first_revoked_while_live": True, "external_notifications": False}
                args.report.write_text(json.dumps(proof, indent=2) + "\n", encoding="utf-8")
                print(json.dumps(proof), flush=True)
            finally:
                browser.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("work-directory", "models", "video", "scenarios", "ffmpeg", "mediamtx",
                 "caddy", "chromium", "cv-python", "report"):
        parser.add_argument("--" + name, type=lambda value: Path(value).resolve(), required=True)
    run(parser.parse_args())


if __name__ == "__main__":
    main()
