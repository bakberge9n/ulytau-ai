"""Exercise two isolated browser phone publishers and the real RTSP workers."""
from base64 import b64decode
from contextlib import ExitStack, closing
from hashlib import sha256
import argparse
import json
import os
from pathlib import Path
from secrets import token_urlsafe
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


RELAY_ONLY_CONTEXT = """(() => {
  const Original = window.RTCPeerConnection;
  window.relayFixturePeers = [];
  window.RTCPeerConnection = class extends Original {
    constructor(options = {}) {
      super({...options, iceTransportPolicy: 'relay'});
      window.relayFixturePeers.push(this);
    }
  };
})();"""


def relay_connection_stats(page):
    return page.evaluate("""async () => {
      const result = [];
      for (const peer of window.relayFixturePeers) {
        if (peer.connectionState !== 'connected') continue;
        const stats = await peer.getStats();
        for (const report of stats.values()) {
          if (report.type !== 'transport' || !report.selectedCandidatePairId) continue;
          const pair = stats.get(report.selectedCandidatePairId);
          const candidate = stats.get(pair?.localCandidateId);
          const config = peer.getConfiguration();
          result.push({
            browser_policy: config.iceTransportPolicy,
            selected_candidate_type: candidate?.candidateType,
            relay_transport: candidate?.relayProtocol,
            sent_bytes: pair?.bytesSent || 0,
            received_bytes: pair?.bytesReceived || 0,
            ephemeral_turn_configured: config.iceServers.some(server =>
              String(server.urls).startsWith('turn:') && /^[0-9]+(?::|$)/.test(server.username || '') &&
              typeof server.credential === 'string' && server.credential.length > 0)
          });
        }
      }
      return result;
    }""")


def assert_relay_path(phones, viewer):
    publishers = [item for phone in phones for item in relay_connection_stats(phone)]
    viewers = relay_connection_stats(viewer)
    assert len(publishers) == len(viewers) == 2
    assert all(entry["browser_policy"] == "relay" and entry["selected_candidate_type"] == "relay"
               and entry["ephemeral_turn_configured"] for entry in [*publishers, *viewers])
    return publishers, viewers


def write_production_report(args, rows, ids, work, natural, anonymous_status, natural_started_at):
    assert len(rows) == 2, "Expected exactly two completed violation episodes"
    summaries = []
    for cid, expected in zip(ids, ("fixed", "cured")):
        row, = (entry for entry in rows if entry[0] == cid)
        _, status, before, after, first_at, detected_at, fixed_at, departed_at, plate, valid = row
        assert status == expected
        assert 120 <= detected_at - first_at < 123
        if expected == "fixed":
            assert 60 <= fixed_at - detected_at < 63 and before != after
        else:
            assert first_at >= natural_started_at
            assert fixed_at is None and not after and 0 < departed_at - detected_at < 60
        proof = []
        for filename in (before, after):
            if not filename:
                continue
            path = (work / filename).resolve()
            assert path.is_relative_to(work / "data/frames")
            jpeg = path.read_bytes()
            width = cv2.imdecode(np.frombuffer(jpeg, np.uint8), 1).shape[1]
            assert jpeg.startswith(b"\xff\xd8")
            proof.append({"sha256": sha256(jpeg).hexdigest(), "width": width})
        assert len(proof) == (2 if expected == "fixed" else 1)
        summaries.append({
            "source": "synthetic marked parked scene (repeating 10 seconds)" if expected == "fixed" else
                      "continuous MEVA G328 recording at 1x",
            "status": status,
            "detection_from_first_observed_seconds": round(detected_at - first_at, 3),
            "fix_after_detection_seconds": round(fixed_at - detected_at, 3) if fixed_at else None,
            "departure_after_detection_seconds": round(departed_at - detected_at, 3) if departed_at else None,
            "valid_plate": bool(valid),
            "expected_synthetic_plate": plate == "743 BMT 15" if expected == "fixed" else None,
            "evidence": proof,
        })
    with closing(sqlite3.connect((work / "data/ulytau.db").as_uri() + "?mode=ro", uri=True)) as db:
        jobs, = db.execute("SELECT COUNT(*) FROM notification_jobs").fetchone()
        passing, = db.execute("""SELECT COUNT(*) FROM zone_visits
                              WHERE camera_id=? AND state='departed' AND violation_id IS NOT NULL""",
                              (ids[1],)).fetchone()
    assert jobs == 0 and passing >= 1
    proof = {
        "source": "two Edge virtual phones over QR, WHIP, local MediaMTX and RTSP",
        "https": "localhost via Caddy with isolated local CA exception",
        "policy": [120, 60], "configured_sample_fps": 2, "episodes": summaries,
        "natural_video_sha256": natural["sha256"],
        "natural_preroll": "blank frames shown while both workers start; no vehicles before the recording",
        "anonymous_view_http": anonymous_status,
        "notification_jobs": jobs, "natural_departure_visit_linked": True,
    }
    args.report.write_text(json.dumps(proof, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(proof), flush=True)


def check_phone_monitor(args, work, ids, phones, page, dialog, launch, entry, signal_port, media_session):
    """Confirm default debounce against two live WebRTC-to-RTSP sources."""
    first, second = ids
    trace = []

    def api(path):
        return page.evaluate("async path => (await request(path)).json()", path)

    def health(camera, state):
        data = api("/api/map/cameras")
        item = next(item["health"] for item in data["items"] if item["id"] == camera)
        return item if item["state"] == state else None

    def incidents():
        return api("/api/camera-incidents")["items"]

    def mark(step, **details):
        trace.append({"step": step, **details})
        print(json.dumps(trace[-1]), flush=True)

    def drop():
        published = media_session(first, "whip")
        assert published
        phones[0].context.set_offline(True)
        expect(phones[0].locator("#phone-status")).to_contain_text("Нет сети")
        with urlopen(Request(f"http://127.0.0.1:{signal_port}{published[1]}", method="DELETE"),
                     timeout=5) as removed:
            assert removed.status in (200, 204)

    monitor = launch("monitor", [sys.executable, *entry, "monitor"])
    wait_until(lambda: health(first, "healthy") and health(second, "healthy"),
               85, "Both workers did not qualify their decoded frames")
    assert not incidents()
    watch = media_session(second, "whep")
    assert watch
    second_video = dialog.locator(".phone-stream").nth(1).locator("video")
    playback = second_video.evaluate("video => video.currentTime")
    mark("both_sources_healthy")

    drop()
    lost = wait_until(lambda: health(first, "offline"), 155, "Phone loss did not reach the default outage threshold")
    first_id = lost["incident_id"]
    row, = incidents()
    assert row["id"] == first_id and row["closed_t"] is None
    assert row["reason"] in {"stream_interrupted", "stale_frame", "source_unavailable"}
    assert row["detected_t"] - row["started_t"] >= 15
    assert health(second, "healthy") and media_session(second, "whep") == watch
    mark("one_confirmed_outage", incident_id=first_id, reason=row["reason"],
         failure_confirmation_seconds=round(row["detected_t"] - row["started_t"], 3))

    old_heartbeat = api("/api/map/cameras")["monitor"]["updated_at"]
    stop(monitor)
    launch("monitor-restarted", [sys.executable, *entry, "monitor"])
    wait_until(lambda: (api("/api/map/cameras")["monitor"]["updated_at"] or 0) > old_heartbeat,
               20, "Fresh monitor heartbeat missing after restart")
    persisted, = incidents()
    assert persisted["id"] == first_id and persisted["closed_t"] is None
    mark("restart_preserved_same_open_incident", incident_id=first_id)

    with phones[0].expect_response(lambda reply: reply.url.endswith("/whip") and
                                   reply.request.method == "POST" and reply.status == 201, timeout=32000):
        phones[0].context.set_offline(False)
    wait_until(lambda: health(first, "recovering"), 65, "First stable phone frames did not start recovery")
    recovering, = incidents()
    assert recovering["closed_t"] is None
    mark("decodable_frames_recovering", incident_id=first_id)
    wait_until(lambda: health(first, "healthy"), 35, "Phone did not sustain fresh decoded frames")
    recovered, = incidents()
    seconds = recovered["closed_t"] - recovered["recovered_t"]
    assert recovered["id"] == first_id and recovered["close_reason"] == "recovered" and seconds >= 10
    mark("stable_recovery_confirmed", incident_id=first_id, confirmation_seconds=round(seconds, 3))

    drop()
    repeated = wait_until(lambda: health(first, "offline"), 155, "Second phone loss did not create an incident")
    second_id = repeated["incident_id"]
    after = {row["id"]: row for row in incidents()}
    assert first_id != second_id and set(after) == {first_id, second_id}
    assert after[first_id]["close_reason"] == "recovered" and after[second_id]["closed_t"] is None
    assert all(row["camera_id"] == first for row in after.values())
    assert health(second, "healthy") and media_session(second, "whep") == watch
    assert second_video.evaluate("video => video.currentTime") > playback + 2
    mark("repeat_outage_is_distinct", incident_id=second_id, second_view_preserved=True)
    with closing(sqlite3.connect((work / "data/ulytau.db").as_uri() + "?mode=ro", uri=True)) as db:
        jobs, = db.execute("SELECT COUNT(*) FROM notification_jobs").fetchone()
    assert jobs == 0
    proof = {"source": "two virtual Edge phones via QR, local HTTPS, WHIP, MediaMTX and RTSP/TCP",
             "outage": "one browser loses HTTP; its own broker publication is closed",
             "scan_seconds": 5, "startup_grace_seconds": 180, "failure_after_seconds": 15,
             "stale_after_seconds": 30, "recover_after_seconds": 10, "notification_jobs": jobs,
             "trace": trace}
    args.report.write_text(json.dumps(proof, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(proof), flush=True)


def check_webkit_capability_message(playwright, origin, invitation, password):
    # This Windows WebKit build does not provide WebRTC. Check the real UI
    # presents that limit and leaves the camera and signaling idle.
    browser = playwright.webkit.launch(headless=True)
    try:
        with browser.new_context(**playwright.devices["iPhone 13"], ignore_https_errors=True) as context:
            signaling = []
            context.on("request", lambda req: signaling.append(req.method)
                       if req.url.endswith(("/whip", "/whep")) else None)
            phone = context.new_page()
            phone.goto(invitation)
            assert phone.evaluate("typeof RTCPeerConnection") == "undefined"
            phone.locator("#phone-permission").click()
            message = "Для видеосвязи нужен современный браузер с поддержкой WebRTC."
            expect(phone.locator("#phone-status")).to_have_text(message)
            expect(phone.locator("#phone-start")).to_be_disabled()

            page = context.new_page()
            page.goto(origin)
            page.locator("#username").fill("operator")
            page.locator("#password").fill(password)
            page.locator("#loginButton").click()
            page.locator("#tab-cameras").click()
            page.locator("#openPhoneCameras").click()
            card = page.locator(".phone-stream").filter(has_text="Тестовый телефон 2")
            card.get_by_role("button", name="Смотреть").click()
            expect(card.locator("p")).to_have_text(message)
            assert not signaling, signaling
        return {"version": browser.version, "profile": "iPhone 13 emulation",
                "publisher_and_viewer_explain_missing_webrtc": True, "signaling_requests": 0}
    finally:
        browser.close()


def run(args):
    work = Path(tempfile.mkdtemp(prefix="ylg-phones-", dir=args.work_directory)).resolve()
    print("Isolated test folder:", work, flush=True)
    http, tls, rtsp, signal_port, udp = [port() for _ in range(4)] + [port(socket.SOCK_DGRAM)]
    assert len({http, tls, rtsp, signal_port}) == 4
    origin = f"https://localhost:{tls}"
    private = initialize(work, origin)
    content = private.read_text(encoding="utf-8")
    roles = dict(line.split("=", 1) for line in content.splitlines() if line.startswith(
        ("ULYTAU_OPERATOR_PW=", "ULYTAU_INSPECTOR_PW=", "ULYTAU_ADMIN_PW=")))
    private.write_text(content.replace("ULYTAU_MODELS=models", f"ULYTAU_MODELS={args.models}") + "\n"
                       f"ULYTAU_PHONE_ENABLED=1\nULYTAU_PHONE_WEBRTC_PORT={signal_port}\n"
                       f"ULYTAU_PHONE_RTSP_PORT={rtsp}\n", encoding="utf-8")
    scenarios = json.loads(args.scenarios.read_text(encoding="utf-8"))
    test = scenarios["synthetic-readable-plate-120-60"]
    natural = scenarios["real-departure-120-60"] if args.natural_video else None
    assert sha256(args.video.read_bytes()).hexdigest() == test["sha256"]
    if natural:
        assert sha256(args.natural_video.read_bytes()).hexdigest() == natural["sha256"]
    fixture = work / "virtual-camera.mp4"
    subprocess.run([str(args.ffmpeg), "-hide_banner", "-loglevel", "error", "-ss", "10", "-i", str(args.video),
                    "-t", "10", "-vf", "fps=10,scale=640:426,drawbox=x=0:y=0:w=45:h=12:color=red:t=fill:enable='mod(n,2)'",
                    "-pix_fmt", "yuv420p", "-an", "-c:v", "libx264", "-preset", "ultrafast", str(fixture)],
                   check=True, timeout=60)
    if natural:
        # Keep the licensed clip contiguous at its original speed and size.
        subprocess.run([str(args.ffmpeg), "-hide_banner", "-loglevel", "error", "-i", str(args.natural_video),
                        "-an", "-c:v", "copy", str(work / "natural-camera.mp4")], check=True, timeout=30)
    broker_env = {
        "MTX_RTSPADDRESS": f"127.0.0.1:{rtsp}",
        "MTX_WEBRTCADDRESS": f"127.0.0.1:{signal_port}",
        "MTX_WEBRTCLOCALUDPADDRESS": f"127.0.0.1:{udp}",
        "MTX_WEBRTCADDITIONALHOSTS": "127.0.0.1",
    }
    turn_kind = socket.SOCK_DGRAM if args.turn_transport == "udp" else socket.SOCK_STREAM
    turn_port = port(turn_kind) if args.turn_relay else None
    if turn_port:
        assert turn_port not in (http, tls, rtsp, signal_port, udp)
        turn_secret = token_urlsafe(32)
        broker_env.update(
            MTX_WEBRTCICESERVERS2_0_URL=f"turn:127.0.0.1:{turn_port}?transport={args.turn_transport}",
            MTX_WEBRTCICESERVERS2_0_USERNAME="AUTH_SECRET",
            MTX_WEBRTCICESERVERS2_0_PASSWORD=turn_secret,
            MTX_WEBRTCICESERVERS2_0_CLIENTONLY="yes",
        )
    broker_config = ROOT / "scripts/mediamtx.phone.example.yml"
    config_file = work / "Caddyfile"
    config_file.write_text(f"{{\n admin off\n auto_https disable_redirects\n skip_install_trust\n}}\n"
                           f"{origin} {{\n bind 127.0.0.1\n tls internal\n"
                           f" @fixtures path /virtual-camera.mp4 /natural-camera.mp4\n"
                           f" handle @fixtures {{\n root * \"{work.as_posix()}\"\n file_server\n }}\n"
                           f" handle {{\n reverse_proxy 127.0.0.1:{http}\n }}\n}}\n",
                           encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith(
        ("ULYTAU_", "TELEGRAM_", "SMTP_", "GMAIL_", "WHATSAPP_", "PYTHONPATH", "YOLO_", "MTX_"))}
    env.update(PYTHONUTF8="1", PYTHONUNBUFFERED="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1",
               YOLO_CONFIG_DIR=str(work / "ultralytics"), XDG_DATA_HOME=str(work / "caddy-data"),
               XDG_CONFIG_HOME=str(work / "caddy-config"))
    entry = [ROOT / "scripts/run_service.py", "--env-file", private]
    options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}

    def journal(camera_ids, expected=("fixed", "fixed")):
        database = work / "data/ulytau.db"
        try:
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
                entries = db.execute("""SELECT camera_id,status,shot_detect,shot_fix,first_in_zone_t,detected_t,
                                     fixed_t,departed_t,plate,plate_valid
                                     FROM violations WHERE status IN ('fixed','cured') ORDER BY id""").fetchall()
        except sqlite3.Error:
            return None
        return entries if set(zip(camera_ids, expected)) <= {entry[:2] for entry in entries} else None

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
        def launch(label, cmd, overrides=None):
            log = resources.enter_context((work / f"{label}.log").open("wb"))
            proc = subprocess.Popen([str(arg) for arg in cmd], cwd=ROOT, env={**env, **(overrides or {})}, stdout=log,
                                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, **options)
            resources.callback(stop, proc)
            return proc

        if turn_port:
            relay = launch("turn", [args.turn_relay], {"YLG_TEST_TURN_PORT": str(turn_port),
                                                       "YLG_TEST_TURN_SECRET": turn_secret,
                                                       "YLG_TEST_TURN_TRANSPORT": args.turn_transport})
            wait_until(lambda: relay.poll() is None and "Loopback TURN fixture ready" in
                       (work / "turn.log").read_text(encoding="utf-8"), 10, "Loopback TURN relay did not start")
        broker = launch("broker", [args.mediamtx, broker_config], broker_env)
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
                if turn_port:
                    operator_context.add_init_script(RELAY_ONLY_CONTEXT)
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
                                                        permissions=["camera", "geolocation"],
                                                        geolocation={"latitude": 47.8, "longitude": 67.7})
                    if turn_port:
                        phone_context.add_init_script(RELAY_ONLY_CONTEXT)
                    browser_source = {"marker": "red" if index == 1 else "blue",
                                      "natural": bool(natural and index == 2)}
                    phone_context.add_init_script(script=("""(({marker, natural}) => {
                      let phase = 0;
                      const media = navigator.mediaDevices;
                      if (!media) return;
                      media.getUserMedia = async options => {
                        if (options.audio !== false) throw new Error('Unexpected audio request');
                        const source = document.createElement('video');
                        source.src = natural ? '/natural-camera.mp4' : '/virtual-camera.mp4';
                        source.loop = !natural;
                        source.muted = source.playsInline = true;
                        await source.play();
                        let sourceStarted = !natural;
                        if (natural) {
                          source.pause(); source.currentTime = 0;
                          window.runNaturalFixture = async () => {
                            await source.play();
                            const startedAt = Date.now() / 1000;
                            sourceStarted = true;
                            return startedAt;
                          };
                        }
                        const canvas = document.createElement('canvas');
                        canvas.width = source.videoWidth; canvas.height = source.videoHeight;
                        const drawing = canvas.getContext('2d');
                        const timer = setInterval(() => {
                          if (sourceStarted) drawing.drawImage(source, 0, 0, canvas.width, canvas.height);
                          else {
                            drawing.fillStyle = 'black';
                            drawing.fillRect(0, 0, canvas.width, canvas.height);
                          }
                          drawing.fillStyle = ++phase % 2 ? 'white' : 'black';
                          drawing.fillRect(9, 9, 10, 10);
                          drawing.fillStyle = marker;
                          drawing.fillRect(65, 4, 26, 24);
                        }, 90);
                        addEventListener('pagehide', () => {clearInterval(timer); source.pause();});
                        return canvas.captureStream(15);
                      };
                    })(""" + json.dumps(browser_source) + ");"))
                    phone = phone_context.new_page()
                    phones.append(phone)
                    if index == 1:
                        phone.route("**/api/phone-cameras/*/location", lambda route:
                                    route.abort() if route.request.method == "GET" else route.continue_())
                    phone.goto(decoded)
                    phone.locator("#phone-permission").click()
                    expect(phone.locator("#phone-location")).to_be_hidden()
                    with phone.expect_response(lambda result: result.url.endswith("/whip") and result.request.method == "POST",
                                               timeout=30000) as publish:
                        phone.locator("#phone-start").click()
                    assert publish.value.status == 201, publish.value.text()
                    expect(phone.locator("#phone-status")).to_contain_text("LIVE", timeout=25000)
                    assert phone.url == decoded.split("#", 1)[0]
                    if index == 1:
                        phone.locator("#phone-location").click()
                        expect(phone.locator("#phone-location-status")).to_contain_text("Координаты сохранены")
                        mapped = page.evaluate("async () => (await request('/api/map/cameras')).json()")
                        located = next(item for item in mapped["items"] if item["id"] == ids[0])
                        assert (located["latitude"], located["longitude"]) == (47.8, 67.7)
                        print("Phone shared one fixture location on the QR page after publishing; operator map received it", flush=True)
                print("Both QR codes decoded and both phone WebRTC publishers are connected", flush=True)
                settings = work / "config/settings.json"
                raw = json.loads(settings.read_bytes())
                raw["zones"] = [{"id": "ZONE-" + str(index), "camera_id": cid, "kind": "forbidden",
                                 "name": "Replay test zone",
                                 "polygon": (natural if index == 1 and natural else test)["zone"]}
                                for index, cid in enumerate(ids)]
                raw["cameras"] = [camera for camera in raw["cameras"] if camera["id"] in ids]
                thresholds = [120, 60] if natural else [3, 3]
                raw["yellow_line"].update(threshold_n_sec=thresholds[0], cure_sec=thresholds[1])
                processing_fps = args.turn_worker_fps if turn_port else (2 if natural else 1)
                for index, camera in enumerate(raw["cameras"]):
                    camera["fps_process"] = processing_fps
                    camera.update(latitude=47.75 + index / 100, longitude=67.70)
                    if args.monitor_outage:
                        camera["monitoring_enabled"] = True
                if args.monitor_outage:
                    from backend.app.monitoring import DEFAULTS

                    raw["monitoring"] = dict(DEFAULTS)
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
                if turn_port:
                    assert_relay_path(phones, page)
                    print("Two WHIP and two WHEP selected ICE pairs use a relay candidate", flush=True)
                if args.monitor_outage:
                    check_phone_monitor(args, work, ids, phones, page, dialog, launch, entry,
                                        signal_port, media_session)
                    return
                if natural:
                    wait_until(lambda: all(worker(cam).get("state") == "running" for cam in ids),
                               80, "Both workers did not begin observing the clips")
                    natural_started_at = phones[1].evaluate("window.runNaturalFixture()")
                    print("Both workers see fresh frames. Continuous departure recording started at 1x.", flush=True)
                    rows = wait_until(lambda: journal(ids, ("fixed", "cured")), 245,
                                      "Expected one fixed and one cured event under the 120 + 60 policy")
                    write_production_report(args, rows, ids, work, natural, denied.status, natural_started_at)
                    return
                rows = wait_until(lambda: journal(ids), 150, "No fixed event from both real workers")
                assert fleet.poll() is None
                evidence = {}
                for cid, status, before, after, *_ in rows:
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
                journal_tables = {}
                for cid in ids:
                    table = page.evaluate("""async id => (await request('/api/violations?camera_id=' +
                      encodeURIComponent(id) + '&limit=100')).json()""", cid)
                    assert table and all(row["camera_id"] == cid for row in table)
                    journal_tables[cid] = table
                displayed = [len(journal_tables[cid]) for cid in ids]
                if turn_port:
                    diagnostics = []
                    for cid in ids:
                        metrics = page.evaluate("""async id => (await request('/api/phone-cameras/' +
                          encodeURIComponent(id) + '/diagnostics')).json()""", cid)
                        assert metrics["camera_id"] == cid
                        assert metrics["received_frames"] >= metrics["submitted_frames"] == metrics["analyzed_frames"] > 0
                        assert metrics["input_fps"] > 0 and metrics["analysis_fps"] > 0 and metrics["analysis_errors"] == 0
                        diagnostics.append({key: metrics[key] for key in (
                            "received_frames", "submitted_frames", "analyzed_frames", "input_fps",
                            "analysis_fps", "analysis_seconds", "analysis_errors")})
                    expect(dialog.locator(".phone-stream small").filter(has_text="Аналитика работает")).to_have_count(
                        2, timeout=15000)
                    sustained_frames = []
                    if processing_fps == 1:
                        before = [worker(cid) for cid in ids]
                        assert all(r.get("state") == "running" and r.get("stream_observed_since") for r in before), before
                        deadline = time.monotonic() + 20
                        while time.monotonic() < deadline:
                            time.sleep(1)
                            after = [worker(cid) for cid in ids]
                            for start, current in zip(before, after, strict=True):
                                assert current.get("state") == "running", current
                                assert current.get("stream_observed_since") == start["stream_observed_since"], current
                        sustained_frames = [end["frames"] - start["frames"]
                                            for start, end in zip(before, after, strict=True)]
                        assert min(sustained_frames) >= 14, sustained_frames
                    publishers, viewers = assert_relay_path(phones, page)
                    assert all(entry.get("relay_transport") == args.turn_transport for entry in publishers + viewers)
                    assert all(entry["sent_bytes"] > 10000 for entry in publishers)
                    assert all(entry["received_bytes"] > 10000 for entry in viewers)
                    proof = {"source": "two Edge virtual phones via app HTTPS and loopback authenticated TURN",
                             "turn_transport": args.turn_transport,
                             "broker_configuration": broker_config.relative_to(ROOT).as_posix(),
                             "configured_worker_fps": processing_fps,
                             "publisher_stats": publishers, "viewer_stats": viewers,
                             "worker_diagnostics": diagnostics,
                             "same_source_rtsp_and_jpeg_confirmed": True, "journal_counts": displayed,
                             "anonymous_view_http": denied.status, "external_notifications": False}
                    if sustained_frames:
                        proof["sustained_sample"] = {"seconds_minimum": 20, "processed_frames": sustained_frames,
                                                     "same_worker_observation_epoch": True}
                    args.report.write_text(json.dumps(proof, indent=2) + "\n", encoding="utf-8")
                    print(json.dumps(proof), flush=True)
                    return
                existing_views = {cid: media_session(cid, "whep") for cid in ids}
                assert all(existing_views.values())
                for index, cid in enumerate(ids):
                    streams = dialog.locator(".phone-stream")
                    streams.nth(index).get_by_role("button", name="Увеличить").click()
                    visible = dialog.locator(".phone-stream:visible")
                    expect(visible).to_have_count(1)
                    expect(visible.locator("p")).to_contain_text("LIVE · " + cid, timeout=30000)
                    dialog.get_by_role("button", name="Все потоки").click()
                    expect(visible.locator("p").filter(has_text="LIVE")).to_have_count(2, timeout=30000)
                    assert {current: media_session(current, "whep") for current in ids} == existing_views

                expect(dialog.locator("[data-phone-diagnostics]").filter(has_text="Аналитика работает")).to_have_count(2)
                first = dialog.locator(".phone-stream").first
                first.get_by_role("button", name="Кадр анализа").click()
                expect(first.locator(".phone-analysis-frame")).to_be_visible()
                first.locator(".phone-analysis-frame").evaluate("image => image.decode()")
                for role in ("admin", "inspector"):
                    context = browser.new_context(ignore_https_errors=True)
                    try:
                        role_page = context.new_page()
                        role_page.goto(origin + "/", timeout=30000)
                        role_page.locator("#username").fill(role)
                        role_page.locator("#password").fill(roles[f"ULYTAU_{role.upper()}_PW"])
                        role_page.locator("#loginButton").click()
                        role_page.locator("#tab-map").click()
                        mapped = role_page.locator(f'#mapCameraList [data-map-camera="{ids[0]}"]')
                        expect(mapped).to_contain_text("Аналитика работает", timeout=15000)
                        role_page.locator("#tab-cameras").click()
                        role_page.locator("#openPhoneCameras").click()
                        role_dialog = role_page.locator(".phone-console")
                        expect(role_dialog.locator(".phone-stream")).to_have_count(2)
                        expect(role_dialog.locator("[data-phone-diagnostics]").filter(has_text="Аналитика работает")).to_have_count(2)
                        expect(role_dialog.get_by_role("button", name="Отозвать доступ")).to_have_count(
                            2 if role == "admin" else 0)
                        if role == "inspector":
                            expect(role_dialog.get_by_role("button", name="Выдать QR-код")).not_to_be_visible()
                        role_dialog.locator(".phone-stream").first.get_by_role("button", name="Смотреть", exact=True).click()
                        expect(role_dialog.locator(".phone-stream").first.locator("p")).to_contain_text("LIVE · " + ids[0])
                        role_dialog.get_by_role("button", name="Закрыть").click()
                        role_page.locator("#tab-map").click()
                        mapped.get_by_role("button", name="Смотреть трансляцию").click()
                        mapped_stream = role_dialog.locator(".phone-stream:visible")
                        expect(mapped_stream).to_have_count(1)
                        expect(mapped_stream.locator("p")).to_contain_text("LIVE · " + ids[0])
                        role_dialog.get_by_role("button", name="Закрыть").click()
                        if role == "admin":
                            role_page.locator("#tab-cameras").click()
                            fleet_card = role_page.locator(f'#fleetCameraList [data-camera-id="{ids[0]}"]')
                            fleet_card.get_by_role("button", name="Настроить камеру").click()
                            role_page.locator('[data-camera-editor-pane="source"]').click()
                            expect(role_page.locator("#phoneCameraSource")).to_be_visible()
                            expect(role_page.locator("#cameraSourceForm")).to_have_count(0)
                    finally:
                        context.close()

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
                page.evaluate("renderCameras()")
                expect(page.locator("#cameraFilter")).to_have_value(ids[1])
                event_id = journal_tables[ids[1]][0]["id"]
                page.locator(f'[data-open-record="{event_id}"]').click()
                record = page.locator("#recordDialog")
                expect(record.locator("#recordTitle")).to_have_text(f"Карточка №{event_id}")
                expect(record.locator("#recordBody")).to_contain_text(ids[1])
                record.get_by_role("button", name="Смотреть камеру события").click()
                expect(record).not_to_be_visible()
                expect(dialog.locator(".phone-stream:visible")).to_have_count(1)
                expect(dialog.locator(".phone-stream:visible p")).to_contain_text("LIVE · " + ids[1], timeout=30000)
                expect(phones[1].locator("#phone-stop")).to_be_enabled()
                phones[1].locator("#phone-stop").click()
                expect(phones[1].locator("#phone-status")).to_have_text("Трансляция остановлена.")
                expect(phones[1].locator("#phone-start")).to_be_disabled()
                assert phones[1].locator("#phone-preview").evaluate("video => video.srcObject === null")
                assert media_session(ids[1], "whip") is None
                expect(dialog.locator(".phone-stream:visible p")).not_to_contain_text("LIVE", timeout=18000)
                proof = {"browser": "Edge, two browser-injected virtual cameras from marked synthetic recording",
                         "broker_configuration": broker_config.relative_to(ROOT).as_posix(),
                         "https": "localhost through Caddy",
                         "local_ca_certificate_bypassed_in_client": True, "rtsp": "loopback TCP",
                         "configured_test_seconds": [3, 3], "camera_count": len(ids), "journal_counts": displayed,
                         "phone_view_roles": ["operator", "admin", "inspector"], "analysis_frame_decoded": True,
                         "analysis_status_and_camera_navigation_from_map": True,
                         "admin_phone_source_is_qr_managed": True,
                         "whep_sessions_preserved_on_view_switch": True,
                         "frames_per_camera": [len(value) for value in evidence.values()],
                         "camera_marks_identify_their_own_jpeg": True,
                         "both_qr_codes_decoded": True, "both_protected_views": True, "anonymous_view_status": denied.status,
                         "both_cameras_selected_individually_and_grid_restored": True,
                         "event_card_opened_its_camera_stream": True,
                         "new_camera_journal_filter_survived_render": True,
                         "publisher_stop_removed_source_and_live_status": True,
                         "journal_ui_selected_second_camera": True,
                         "first_recovered_publication_and_view": True,
                         "first_worker_observed_fresh_frames_after_reconnect": True,
                         "second_view_session_survived": True,
                         "first_revoked_while_live": True, "external_notifications": False}
                if args.check_webkit:
                    invite_url = page.evaluate("""async () => (await (await request('/api/phone-cameras/invitations',
                        {method: 'POST', headers: {'Content-Type': 'application/json'},
                         body: JSON.stringify({name: 'WebKit compatibility test'})})).json()).url""")
                    proof["webkit_capability_message"] = check_webkit_capability_message(
                        playwright, origin, invite_url, roles["ULYTAU_OPERATOR_PW"])
                    proof["edge_missing_h264_reported"] = page.evaluate("""() => {
                        const getCapabilities = RTCRtpSender.getCapabilities;
                        RTCRtpSender.getCapabilities = () => ({codecs: []});
                        try { PhoneRTC.supportedCodecs(); return false; }
                        catch (error) { return error instanceof PhoneRTC.UnsupportedBrowser && error.message.includes('H.264'); }
                        finally { RTCRtpSender.getCapabilities = getCapabilities; }
                    }""")
                    assert proof["edge_missing_h264_reported"]
                args.report.write_text(json.dumps(proof, indent=2) + "\n", encoding="utf-8")
                print(json.dumps(proof), flush=True)
            finally:
                browser.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("work-directory", "models", "video", "scenarios", "ffmpeg", "mediamtx",
                 "caddy", "chromium", "cv-python", "report"):
        parser.add_argument("--" + name, type=lambda value: Path(value).resolve(), required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--natural-video", type=lambda value: Path(value).resolve(),
                      help="Run the 120+60 policy using this continuous MEVA clip for camera 2")
    mode.add_argument("--monitor-outage", action="store_true",
                      help="Verify default outage and recovery intervals with two decoded phone streams")
    mode.add_argument("--turn-relay", type=lambda value: Path(value).resolve(),
                      help="Run browsers with relay-only ICE through a loopback TURN fixture executable")
    parser.add_argument("--turn-transport", choices=("udp", "tcp"), default="udp")
    parser.add_argument("--turn-worker-fps", type=float, choices=(0.5, 1.0), default=0.5,
                        help="Set the real CV sampling rate for a TURN performance check")
    parser.add_argument("--check-webkit", action="store_true",
                        help="Also check the missing-WebRTC message on Windows Playwright WebKit")
    args = parser.parse_args()
    if args.check_webkit and (args.natural_video or args.monitor_outage or args.turn_relay):
        parser.error("--check-webkit requires the direct two-stream scenario")
    run(args)


if __name__ == "__main__":
    main()
