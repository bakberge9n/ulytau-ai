"""Measure two real CV workers and fault isolation on licensed MEVA loopback feeds."""
import argparse
from contextlib import ExitStack, closing
from hashlib import file_digest, sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
from urllib.error import URLError
from urllib.request import Request, urlopen

import cv2
from PIL import Image
import psutil


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.init_instance import initialize

FPS_IN = 10
FPS_PROCESS = 2
RECOVERY_AFTER_S = 10
START = time.monotonic()
TRACE = []
CAMERAS = {
    'MEVA-A': {'file': '2018-03-07.11-05-01.11-10-01.school.G328.r13.avi', 'offset_s': 114,
               'sha256': '5cd84e07641d5bb3a5d521a8e62bc465b941353e7301f5b7844901792f331adb',
               'crop': (160, 420, 864, 580),
               'zone': [[.298611, .832759], [.420139, .832759], [.420139, .931034], [.298611, .931034]]},
    'MEVA-B': {'file': '2018-03-05.13-15-00.13-20-00.hospital.G341.r13.avi', 'offset_s': 153,
               'sha256': '460f54fc9937d0ee27a49d976e1576ea5231d1a6657ab18b343ac3be1ec53028',
               'crop': None,
               'zone': [[.853, .45], [.995, .45], [.995, .66], [.853, .66]]},
}


def mark(event, **detail):
    row = {'event': event, 'elapsed_s': round(time.monotonic() - START, 3), **detail}
    TRACE.append(row)
    print(json.dumps(row), flush=True)


def jpeg_sequence(path, offset, crop):
    capture = cv2.VideoCapture(str(path))
    try:
        fps = round(capture.get(cv2.CAP_PROP_FPS))
        assert capture.isOpened() and fps > 0
        capture.set(cv2.CAP_PROP_POS_FRAMES, offset * fps)
        frames = []
        step = max(1, round(fps / FPS_IN))
        for i in range(12 * fps):
            ok, image = capture.read()
            if not ok:
                break
            if i % step == 0:
                if crop:
                    x, y, w, h = crop
                    image = image[y:y+h, x:x+w]
                height, width = image.shape[:2]
                if width > 960:
                    image = cv2.resize(image, (960, round(height * 960 / width)), interpolation=cv2.INTER_AREA)
                ok, jpeg = cv2.imencode('.jpg', image, [cv2.IMWRITE_JPEG_QUALITY, 82])
                assert ok
                frames.append(jpeg.tobytes())
        assert len(frames) >= 80 and len({sha256(frame).digest() for frame in frames}) > 20
        resolution = cv2.imdecode(jpeg, cv2.IMREAD_COLOR).shape[:2][::-1]
        return frames, list(resolution)
    finally:
        capture.release()


def make_server(feeds, enabled):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            return

        def do_GET(self):
            camera = self.path.removeprefix('/')
            if camera not in feeds or not enabled[camera].is_set():
                self.send_error(503 if camera in feeds else 404)
                return
            self.send_response(200)
            self.send_header('Content-Type', 'multipart/x-mixed-replace;boundary=frame')
            self.end_headers()
            period = 1 / FPS_IN
            next_time = time.monotonic()
            try:
                while enabled[camera].is_set():
                    index = int((time.monotonic() - START) * FPS_IN)
                    jpeg = feeds[camera][index % len(feeds[camera])]
                    self.wfile.write(f'--frame\r\nContent-Type: image/jpeg\r\nContent-Length: {len(jpeg)}\r\n\r\n'.encode() + jpeg + b'\r\n')
                    self.wfile.flush()
                    next_time = max(next_time + period, time.monotonic())
                    time.sleep(max(0.0, next_time - time.monotonic()))
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                pass

    return ThreadingHTTPServer(('127.0.0.1', 0), Handler)


def stop(process):
    if process.poll() is not None:
        return
    try:
        if os.name == 'nt':
            process.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            process.terminate()
        process.wait(timeout=25)
    except (OSError, subprocess.TimeoutExpired):
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def wait_for(predicate, seconds, description):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            value = predicate()
            if value:
                return value
        except URLError:
            pass
        time.sleep(.25)
    raise AssertionError('Timeout: ' + description)


def load_workers(fleet):
    return {p.pid: p for p in psutil.Process(fleet.pid).children(recursive=True)
            if p.is_running()}


def usage(processes):
    rows = {}
    for pid, process in processes.items():
        try:
            cpu = process.cpu_times()
            rows[pid] = (cpu.user + cpu.system, process.memory_info().rss)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return rows


def db_check(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        return {'sqlite': conn.execute('PRAGMA quick_check').fetchone()[0],
                'notification_jobs': conn.execute('SELECT COUNT(*) FROM notification_jobs').fetchone()[0],
                'fixed_violations': conn.execute("SELECT COUNT(*) FROM violations WHERE status='fixed'").fetchone()[0]}


def run(private, inputs, models):
    fixtures, geometry, clips = {}, {}, {}
    for camera, case in CAMERAS.items():
        with (inputs / case['file']).open('rb') as source:
            assert file_digest(source, 'sha256').hexdigest() == case['sha256'], 'MEVA source checksum differs'
        fixtures[camera], geometry[camera] = jpeg_sequence(inputs / case['file'], case['offset_s'], case['crop'])
        clips[camera] = {key: case[key] for key in ('file', 'sha256', 'offset_s', 'crop')}
    enabled = {camera: threading.Event() for camera in CAMERAS}
    for event in enabled.values():
        event.set()
    with make_server(fixtures, enabled) as feed, ExitStack() as resources:
        thread = threading.Thread(target=feed.serve_forever, daemon=True)
        thread.start()
        resources.callback(feed.shutdown)
        resources.callback(lambda: [event.clear() for event in enabled.values()])
        with socket.socket() as reserve:
            reserve.bind(('127.0.0.1', 0))
            api_port = reserve.getsockname()[1]
        origin = f'http://127.0.0.1:{api_port}'
        env_path = initialize(private, origin)
        env_lines = env_path.read_text(encoding='utf-8').splitlines()
        password = next(line.partition('=')[2] for line in env_lines if line.startswith('ULYTAU_OPERATOR_PW='))
        env_path.write_text('\n'.join(f'ULYTAU_MODELS={models}' if line == 'ULYTAU_MODELS=models' else line
                                       for line in env_lines) + '\n', encoding='utf-8')
        cfg_path = private / 'config/settings.json'
        cfg = json.loads(cfg_path.read_bytes())
        cfg['cameras'] = [{'id': camera, 'address': camera, 'role': 'yellow_line', 'enabled': True,
                           'fps_process': FPS_PROCESS, 'monitoring_enabled': True,
                           'stream_url': f'http://127.0.0.1:{feed.server_port}/{camera}'} for camera in CAMERAS]
        cfg['zones'] = [{'id': camera, 'camera_id': camera, 'kind': 'forbidden', 'name': camera,
                         'polygon': case['zone']} for camera, case in CAMERAS.items()]
        cfg['monitoring'] = {'enabled': True, 'stale_after_sec': 30, 'failure_after_sec': 15,
                             'startup_grace_sec': 180, 'recovery_after_sec': RECOVERY_AFTER_S}
        assert cfg['yellow_line']['threshold_n_sec'] == 120 and cfg['yellow_line']['cure_sec'] == 60
        cfg_path.write_text(json.dumps(cfg), encoding='utf-8')

        def start(service, *args):
            log = resources.enter_context((private / (service + '.log')).open('ab'))
            options = {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt' else {'start_new_session': True}
            env = dict(os.environ, ULYTAU_VEHICLE_WEIGHTS=str(models / 'yolo11n.pt'),
                       YOLO_CONFIG_DIR=str(models / 'ultralytics-settings'),
                       OMP_NUM_THREADS='2', MKL_NUM_THREADS='2', PYTHONUNBUFFERED='1', PYTHONIOENCODING='utf-8')
            for key in ('ULYTAU_OCR_MODEL_PATH','ULYTAU_OCR_CONFIG_PATH'):
                env.pop(key, None)
            proc = subprocess.Popen([sys.executable, str(ROOT / 'scripts/run_service.py'),
                                     '--env-file', str(env_path), service, *args], cwd=ROOT, env=env,
                                    stdout=log, stderr=subprocess.STDOUT, **options)
            resources.callback(stop, proc)
            return proc

        def api(path, secret=None, payload=None):
            hdr = {'Authorization': 'Bearer ' + secret} if secret else {}
            if payload:
                hdr['Content-Type'] = 'application/json'
            data = json.dumps(payload).encode() if payload else None
            with urlopen(Request(origin + path, headers=hdr, data=data), timeout=3) as response:
                return json.load(response)

        start('api', '--port', str(api_port))
        wait_for(lambda: api('/api/health'), 18, 'local API')
        token = api('/api/login', payload={'username': 'operator', 'password': password})['token']
        start('monitor')
        fleet = start('fleet', '--max-workers', '2', '--poll-seconds', '1')

        def health():
            return {item['id']: item['health'] for item in api('/api/map/cameras', token)['items']}

        def state(camera, expected):
            info = health().get(camera, {})
            return info if info.get('state') == expected else None

        def worker(camera):
            status = private / 'data/runtime' / (sha256(camera.encode()).hexdigest() + '.json')
            try:
                return json.loads(status.read_bytes())
            except (OSError, ValueError):
                return {}

        def good(camera):
            status = worker(camera)
            return (status.get('state') == 'running' and status.get('detector_ready') is True
                    and status.get('ocr_ready') is True and status.get('frames', 0) > 1)

        def incidents():
            return api('/api/camera-incidents', token)['items']

        wait_for(lambda: all(state(camera, 'healthy') and good(camera) for camera in CAMERAS),
                 95, 'two healthy workers with real models')
        mark('both_workers_healthy')
        for camera, resolution in geometry.items():
            with Image.open(private / 'data/frames/previews' / (sha256(camera.encode()).hexdigest() + '.jpg')) as jpeg:
                jpeg.load()
                assert jpeg.format == 'JPEG' and list(jpeg.size) == resolution
        initial = {camera: worker(camera) for camera in CAMERAS}
        start_time = time.monotonic()
        baseline = usage(load_workers(fleet))
        peak_rss = sum(row[1] for row in baseline.values())
        deadline = start_time + 30
        last = initial
        while time.monotonic() < deadline:
            assert fleet.poll() is None and not incidents()
            assert all(good(camera) and state(camera, 'healthy') for camera in CAMERAS)
            current = usage(load_workers(fleet))
            assert current and set(current) == set(baseline), 'worker restarted during measurement'
            peak_rss = max(peak_rss, sum(row[1] for row in current.values()))
            last = {camera: worker(camera) for camera in CAMERAS}
            time.sleep(.9)
        elapsed = time.monotonic() - start_time
        end_usage = usage(load_workers(fleet))
        cpu_seconds = sum(end_usage[pid][0] - first[0] for pid, first in baseline.items())
        metrics = {'overlap_wall_s': round(elapsed, 3), 'worker_group_cpu_s': round(cpu_seconds, 3),
                   'mean_cpu_logical_cores': round(cpu_seconds / elapsed, 3),
                   'peak_sampled_worker_group_rss_mib': round(peak_rss / 2**20, 2), 'cameras': {}}
        for camera in CAMERAS:
            count = last[camera]['frames'] - initial[camera]['frames']
            measured = last[camera]['last_frame_received_at'] - initial[camera]['last_frame_received_at']
            assert count > 15 and measured > 15
            metrics['cameras'][camera] = {'new_frames': count, 'frame_time_span_s': round(measured, 3),
                'processed_fps': round(count / measured, 3), 'last_reported_frame_age_s': round(last[camera]['frame_age_seconds'], 3),
                'geometry_px': geometry[camera]}
        mark('steady_two_stream_measurement', **metrics)

        enabled['MEVA-A'].clear()
        camera_b = worker('MEVA-B')['frames']
        def offline_a():
            assert state('MEVA-B', 'healthy'), 'other camera lost health during outage'
            return state('MEVA-A', 'offline')
        outage = wait_for(offline_a, 110, 'one confirmed source failure through fleet retries')
        [incident] = incidents()
        assert outage['incident_id'] == incident['id'] and incident['camera_id'] == 'MEVA-A'
        other_frames = worker('MEVA-B')['frames'] - camera_b
        assert other_frames > 0
        mark('first_source_failed_other_kept_processing', incident_id=incident['id'],
             other_camera_new_frames=other_frames)
        enabled['MEVA-A'].set()

        def recovering_a():
            assert state('MEVA-B', 'healthy')
            return state('MEVA-A', 'recovering')
        wait_for(recovering_a, 75, 'return after automatic worker retry')
        mark('first_source_recovery_qualification')

        def recovered_a():
            assert state('MEVA-B', 'healthy')
            state_a = state('MEVA-A', 'healthy')
            return state_a and good('MEVA-A')
        wait_for(recovered_a, 35, 'both cameras healthy after recovery')
        [recovered] = incidents()
        assert recovered['id'] == incident['id'] and recovered['close_reason'] == 'recovered'
        assert recovered['closed_t'] is not None and recovered['recovered_t'] is not None
        recovery_interval = recovered['closed_t'] - recovered['recovered_t']
        assert recovery_interval >= RECOVERY_AFTER_S
        mark('one_incident_closed', recovery_interval_s=round(recovery_interval, 3))
        active = list(load_workers(fleet).values())
        stop(fleet)
        assert fleet.returncode == 0 and not any(p.is_running() for p in active)
        mark('fleet_stopped_all_children')
        checks = db_check(private / 'data/ulytau.db')
        assert checks == {'sqlite': 'ok', 'notification_jobs': 0, 'fixed_violations': 0}
        return {'status': 'passed', 'commit': subprocess.check_output(['git','rev-parse','HEAD'], cwd=ROOT, text=True).strip(),
            'source_mode': 'distinct MEVA file excerpts looped over isolated localhost MJPEG; source time for live runtime',
            'attribution': 'MEVA, Kitware / IARPA, CC BY 4.0, https://mevadata.org/resources/MEVA-data-license.txt',
            'input_fps': FPS_IN, 'requested_fps_each': FPS_PROCESS, 'physical_cpu_cores': psutil.cpu_count(logical=False),
            'logical_cpu_cores': psutil.cpu_count(), 'machine_ram_mib': round(psutil.virtual_memory().total / 2**20, 2),
            'cv_version': cv2.__version__, 'thread_env': {'OMP_NUM_THREADS': 2, 'MKL_NUM_THREADS': 2},
            'measurement': metrics, 'fixtures': clips, 'checks': checks, 'trace': TRACE}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--inputs', type=Path, required=True, help='Directory with the two official MEVA AVI originals')
    parser.add_argument('--models', type=Path, required=True, help='Shared cache populated by check_cv_runtime.py')
    parser.add_argument('--report', type=Path, required=True, help='Write only aggregate metadata and test stages here')
    args = parser.parse_args()
    if psutil.virtual_memory().available < 1600 * 2**20:
        parser.error('Need 1600 MiB of available memory to run two independent real model workers')
    if not (args.models / 'yolo11n.pt').is_file():
        parser.error('Warm the model cache with scripts/check_cv_runtime.py first')
    with TemporaryDirectory(prefix='ulytau-dual-meva-') as folder:
        path = Path(folder)
        commit = subprocess.check_output(['git','rev-parse','HEAD'], cwd=ROOT, text=True).strip()
        try:
            result = run(path, args.inputs.resolve(), args.models.resolve())
        except BaseException:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(json.dumps({'status': 'failed', 'commit': commit, 'trace': TRACE}, indent=2) + '\n', encoding='utf-8')
            for service in ('fleet', 'monitor', 'api'):
                log = path / (service + '.log')
                if log.is_file():
                    print('\n'.join(log.read_text(encoding='utf-8', errors='replace').splitlines()[-35:]), file=sys.stderr)
            raise
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
