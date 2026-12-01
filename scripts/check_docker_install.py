"""Exercise an isolated production API container; no cameras or notifications.

Build first: docker build --target api --tag ulytau-api-ci .
Run on a non-root Linux Docker host: python scripts/check_docker_install.py
The temporary installation and generated credentials are deleted afterwards.
"""
from __future__ import annotations

import argparse
import io
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.init_instance import initialize


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def docker(*arguments, timeout=90, check=True):
    result = subprocess.run(["docker", *arguments], capture_output=True, text=True,
                            timeout=timeout, check=False)
    if check and result.returncode:
        # Docker errors can contain environment values. Do not echo commands or
        # arbitrary output from a container holding installation credentials.
        raise RuntimeError(f"Docker operation {arguments[0]} failed (exit {result.returncode})")
    return result


def published_origin(container):
    binding = docker("port", container, "8000/tcp").stdout.strip()
    require(bool(re.fullmatch(r"127\.0\.0\.1:\d+", binding)), "Unexpected published port binding")
    return "http://" + binding


class Api:
    def __init__(self, origin):
        self.origin = origin
        self.token = ""

    def request(self, path, *, method="GET", payload=None, status=200, headers=None, auth=True):
        extra = dict(headers or {})
        if auth and self.token:
            extra["Authorization"] = "Bearer " + self.token
        body = None
        if payload is not None:
            extra["Content-Type"] = "application/json"
            body = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(self.origin + path, data=body, method=method, headers=extra)
        try:
            response = urllib.request.urlopen(request, timeout=20)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            require(response.status == status, f"{method} {path} returned {response.status}, expected {status}")
            return response.read(), response.headers

    def json(self, path, **kwargs):
        body, headers = self.request(path, **kwargs)
        return json.loads(body), headers

    def ready(self):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                readiness, _ = self.json("/api/ready", auth=False)
                require(readiness == {"component": "api", "status": "ok"}, "Unexpected readiness response")
                return
            except (OSError, RuntimeError):
                time.sleep(.25)
        raise RuntimeError("Production API did not become ready within 60 seconds")


def run(image):
    require(sys.platform.startswith("linux") and hasattr(os, "getuid") and os.getuid() != 0,
            "Run this Docker acceptance check as a non-root Linux user")
    docker("version", "--format", "{{.Server.Version}}")
    checks = []
    container = "ulytau-install-check-" + uuid.uuid4().hex[:12]
    api = None
    credentials = {}
    named_passwords = {key: secrets.token_urlsafe(24) for key in ('shift_operator', 'shift_admin', 'operator_reset')}
    issued_tokens = []
    with tempfile.TemporaryDirectory(prefix="ulytau-install-check-") as temporary:
        instance = Path(temporary)
        env_file = initialize(instance, "http://127.0.0.1:8000")
        credentials = dict(line.split("=", 1) for line in env_file.read_text(encoding="utf-8").splitlines()
                           if line and not line.startswith("#"))
        # The image alone must not start with development/default credentials.
        refused = docker("run", "--rm", "--network", "none", image, "python", "-c",
                         "from backend.app import auth; auth.validate_configuration()", check=False)
        require(refused.returncode != 0 and "ULYTAU_SECRET" in refused.stderr,
                "Unconfigured production image did not reject missing credentials")
        checks.append("production_refuses_missing_credentials")
        try:
            docker("run", "--detach", "--name", container,
                   "--read-only", "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
                   "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true",
                   "--user", f"{os.getuid()}:{os.getgid()}",
                   "--env-file", str(env_file),
                   "--env", "ULYTAU_CONFIG=/app/config/settings.json",
                   "--env", "ULYTAU_DB=/app/data/ulytau.db",
                   "--env", "ULYTAU_FRAMES=/app/data/frames",
                   "--env", "ULYTAU_RUNTIME=/app/data/runtime",
                   "--env", "CAM01_SOURCE=rtsp://127.0.0.1:1/synthetic-install-check",
                   "--mount", f"type=bind,src={instance / 'config'},dst=/app/config",
                   "--mount", f"type=bind,src={instance / 'data'},dst=/app/data",
                   "--publish", "127.0.0.1::8000", image)
            api = Api(published_origin(container))
            api.ready()
            print("Production API became ready before installation checks", flush=True)
            require(docker("inspect", "--format", "{{.HostConfig.ReadonlyRootfs}}", container).stdout.strip() == "true",
                    "Container root filesystem is not read-only")
            docker("exec", container, "python", "-c", """
import os
from pathlib import Path
assert os.geteuid() != 0
probe = Path('/app/data/install-check.tmp')
probe.write_text('synthetic installation check', encoding='utf-8')
probe.unlink()
try:
    Path('/app/root-write-check.tmp').write_text('must fail')
except OSError:
    pass
else:
    raise AssertionError('Container application root unexpectedly writable')
""")
            checks.append("nonroot_readonly_application_and_writable_data")

            api.request("/api/violations", status=401, auth=False)
            api.request("/api/login", method="POST", payload={"username": "admin", "password": "wrong-password"}, status=401)
            login, _ = api.json("/api/login", method="POST", payload={"username": "admin", "password": credentials["ULYTAU_ADMIN_PW"]})
            api.token = login["token"]
            issued_tokens.append(api.token)
            legacy_admin_token = api.token
            require(login["role"] == "admin", "Generated admin credentials returned an unexpected role")
            checks.append("authenticated_production_login")

            settings, original_headers = api.json("/api/settings")
            original_etag = original_headers.get("ETag")
            require(original_etag and settings["zones"] == [], "Fresh installation must have a version and no active example zones")
            zones = [{"id": "ci-zone", "name": "Synthetic installation zone",
                      "camera_id": "CAM-01", "kind": "forbidden",
                      "polygon": [[.1, .1], [.8, .1], [.8, .8], [.1, .8]]}]
            patch = {"zones": zones}
            api.request("/api/settings", method="PUT", payload=patch, status=428)
            _, changed_headers = api.json("/api/settings", method="PUT", payload=patch,
                                          headers={"If-Match": original_etag})
            require(changed_headers.get("ETag") != original_etag, "Saved settings version did not change")
            api.request("/api/settings", method="PUT", payload=patch,
                        headers={"If-Match": original_etag}, status=412)
            require(json.loads((instance / "config/settings.json").read_text(encoding="utf-8"))["zones"] == zones,
                    "Settings did not persist to the writable configuration mount")
            checks.append("settings_persistence_and_optimistic_concurrency")

            # Insert only explicit synthetic data. No CV worker is started.
            docker("exec", container, "python", "-c", """
import time
from backend.app import db
now = time.time()
db.insert('violations', dict(plate='689 BAK 20', plate_valid=1, conf=.9,
    gate='review', status='review', camera_id='CAM-01',
    zone='Synthetic installation zone', address='Synthetic test address',
    detected_t=now, hour=int(now // 3600) % 24, created_at=now,
    review_reason='observation_gap'))
""")
            records, _ = api.json("/api/violations?status=review")
            require(len(records) == 1 and records[0]["plate"] == "689 BAK 20", "Synthetic database event not returned")
            api.request(f"/api/violations/{records[0]['id']}/evidence/detected", status=404)
            xlsx, _ = api.request("/api/reports/violations.xlsx?status=review")
            with zipfile.ZipFile(io.BytesIO(xlsx)) as archive:
                xml = b"\n".join(archive.read(name) for name in archive.namelist() if name.endswith(".xml"))
                require(b"689 BAK 20" in xml, "XLSX report omitted the synthetic event")
            pdf, _ = api.request("/api/reports/violations.pdf?status=review")
            require(pdf.startswith(b"%PDF-") and len(pdf) > 1000, "PDF export is missing or invalid")
            checks.append("database_event_missing_evidence_and_real_binary_exports")

            system, _ = api.json("/api/system")
            require(system["workers"] and all(worker["state"] == "not_started" for worker in system["workers"].values()),
                    "API-only installation incorrectly reports an active camera worker")
            require(not any(system["notification_channels"].values()) and not system["notifications"],
                    "External channels or notification jobs unexpectedly enabled")
            checks.append("camera_and_notification_status_remain_honest")

            inventory, _ = api.json('/api/cameras')
            require(inventory['total'] == len(settings['cameras']) and inventory['services']['monitor']['state'] == 'not_started',
                    'Camera inventory or service status is inconsistent')
            notification_settings, _ = api.json('/api/admin/notifications')
            require(not notification_settings['gmail_enabled'] and not notification_settings['whatsapp_enabled'],
                    'Fresh notification channels must remain disabled')
            team, team_headers = api.json('/api/admin/team')
            require(not team['members'], 'Fresh installation must not include example contacts')
            contact = {'name': 'Synthetic installation teammate', 'role': 'technician',
                       'contacts': {'gmail': 'ci.recipient@example.invalid',
                                    'telegram_username': '@synthetic_install'},
                       'platforms': ['gmail', 'telegram'], 'topics': ['camera_offline']}
            created, _ = api.json('/api/admin/team', method='POST', payload=contact, status=201,
                                  headers={'If-Match': team_headers.get('ETag')})
            member_id = created['member']['id']
            require(created['member']['telegram']['status'] == 'needs_binding',
                    'Unverified Telegram username must not be a ready private destination')
            checks.append('team_directory_accepts_private_preferences_without_external_sends')
            current, metadata = api.json('/api/settings')
            current['cameras'][0]['monitoring_enabled'] = True
            api.json('/api/settings', method='PUT', payload={'cameras': current['cameras']},
                     headers={'If-Match': metadata.get('ETag')})
            docker('exec', container, 'python', '-m', 'backend.monitor', '--once')
            # Expired worker grace alone is an unknown observation, not a
            # stream incident. The monitor never connects to the test URL.
            docker('exec', container, 'python', '-c', """
import time
from backend.app import db
c = db.conn()
c.execute("UPDATE camera_health SET first_seen_t=? WHERE camera_id='CAM-01'", (time.time()-300,))
c.commit()
""")
            docker('exec', container, 'python', '-m', 'backend.monitor', '--once')
            no_stream_proof, _ = api.json('/api/camera-incidents?camera_id=CAM-01&status=open')
            require(no_stream_proof['total'] == 0, 'A missing worker created a camera incident')
            docker('exec', container, 'python', '-c', """
from backend.app import runtime
runtime.write_status('CAM-01', 'error', error_code='source_unavailable', source_kind='live',
                     camera_revision=runtime.camera_config_revision('CAM-01'))
""")
            docker('exec', container, 'python', '-m', 'backend.monitor', '--once')
            # Advance only the observed failure period. The real monitor must
            # still derive the incident and deduplicate subsequent passes.
            docker('exec', container, 'python', '-c', """
import time
from backend.app import db
c = db.conn()
row = c.execute("SELECT state FROM camera_health WHERE camera_id='CAM-01'").fetchone()
assert row['state'] == 'suspect'
c.execute("UPDATE camera_health SET unhealthy_since=? WHERE camera_id='CAM-01'", (time.time()-15,))
c.commit()
""")
            docker('exec', container, 'python', '-m', 'backend.monitor', '--once')
            docker('exec', container, 'python', '-m', 'backend.monitor', '--once')
            incidents, _ = api.json('/api/camera-incidents?camera_id=CAM-01&status=open')
            require(incidents['total'] == 1 and not incidents['items'][0]['notifications'],
                    'Independent monitor lost/duplicated incident or created disabled notification jobs')
            system, _ = api.json('/api/system')
            require(system['services']['monitor']['state'] == 'stopped',
                    'Completed one-shot monitor must not claim it is still running')
            checks.append('independent_monitor_cli_persists_one_synthetic_incident_without_sending')

            # Migrate through the real HTTP API, then persist named identities
            # in the writable volume. These are temporary synthetic accounts.
            users, user_headers = api.json('/api/admin/users')
            require(users['managed'] is False, 'Notification contacts unexpectedly created login accounts')
            named_users = {}
            for username, role in (('shift_operator', 'operator'), ('shift_admin', 'admin')):
                created, user_headers = api.json('/api/admin/users', method='POST', status=201,
                    payload={'username': username, 'display_name': 'Synthetic ' + username,
                             'role': role, 'enabled': True, 'password': named_passwords[username]},
                    headers={'If-Match': user_headers.get('ETag')})
                named_users[username] = created['user']
                require(created['user']['role'] == role and created['user']['id'].startswith('usr_'),
                        'Named account did not receive its own persistent identity and role')
                require('password_hash' not in json.dumps(created) and named_passwords[username] not in json.dumps(created),
                        'Account response disclosed credential material')
            operator_login, _ = api.json('/api/login', method='POST', auth=False,
                payload={'username': 'shift_operator', 'password': named_passwords['shift_operator']})
            pre_restart_operator_token = operator_login['token']
            issued_tokens.append(pre_restart_operator_token)
            admin_login, _ = api.json('/api/login', method='POST', auth=False,
                payload={'username': 'shift_admin', 'password': named_passwords['shift_admin']})
            api.token = admin_login['token']
            issued_tokens.append(api.token)
            require(admin_login['role'] == 'admin' and operator_login['role'] == 'operator',
                    'Named login was incorrectly mapped by username instead of its stored role')
            users, user_headers = api.json('/api/admin/users')
            require(users['managed'] is True, 'First account write did not materialize the managed store')
            # Disabling migrated users must defeat even the still-configured
            # legacy ENV passwords. The named administrator keeps full access.
            for username in ('operator', 'admin'):
                old = next(item for item in users['users'] if item['username'] == username)
                _, user_headers = api.json('/api/admin/users/' + old['id'], method='PUT',
                    payload={**{key: old[key] for key in ('display_name', 'role', 'version')}, 'enabled': False},
                    headers={'If-Match': user_headers.get('ETag')})
                api.request('/api/login', method='POST', auth=False, status=401,
                    payload={'username': username, 'password': credentials['ULYTAU_' + username.upper() + '_PW']})
            api.request('/api/me', auth=False, headers={'Authorization': 'Bearer ' + legacy_admin_token}, status=401)
            stored_accounts = json.loads((instance / 'config/settings.json').read_bytes())['accounts']
            require(all(value not in json.dumps(stored_accounts) for value in named_passwords.values()),
                    'Managed configuration persisted a plaintext account password')
            require(all(item['password_hash'].startswith('pbkdf2_sha256$600000$') for item in stored_accounts['users']),
                    'Managed configuration lacks the expected password KDF profile')
            docker('exec', container, 'python', '-c', """
import os
for name in ('ULYTAU_OPERATOR_PW', 'ULYTAU_ADMIN_PW', 'ULYTAU_INSPECTOR_PW'):
    os.environ.pop(name, None)
from backend.app import auth
auth.validate_configuration()
assert auth.identity('shift_admin')['role'] == 'admin'
assert auth.identity('admin') is None
""")
            checks.append('managed_named_accounts_persist_hashed_credentials_without_legacy_env_backdoor')

            docker("restart", "--time", "5", container)
            # Docker may allocate a different host port when restarting a
            # container whose --publish specification requested a random port.
            # Read the actual binding again instead of probing the old port.
            api.origin = published_origin(container)
            api.ready()
            restored, _ = api.json("/api/settings")
            restored_rows, _ = api.json("/api/violations?status=review")
            require(restored["zones"] == zones and len(restored_rows) == 1,
                    "Configuration or SQLite event did not survive the container restart")
            checks.append("container_restart_preserves_configuration_and_database")
            incidents, _ = api.json('/api/camera-incidents?status=open')
            require(incidents['total'] == 1, 'Camera incident did not survive container restart')
            team, team_headers = api.json('/api/admin/team')
            require(len(team['members']) == 1 and team['members'][0]['id'] == member_id
                    and all(team['members'][0][key] == value for key, value in contact.items()
                            if key != 'contacts')
                    and team['members'][0]['contacts']['gmail'] == contact['contacts']['gmail'],
                    'Team member and notification preferences did not survive container restart')
            changed, changed_headers = api.json('/api/admin/team/' + member_id, method='PUT',
                payload=dict(contact, name='Synthetic updated teammate', enabled=False),
                headers={'If-Match': team_headers.get('ETag')})
            require(changed['member']['delivery']['gmail']['status'] == 'disabled',
                    'Disabling a saved teammate did not disable the route')
            api.json('/api/admin/team/' + member_id, method='DELETE',
                     headers={'If-Match': changed_headers.get('ETag')})
            require(not api.json('/api/admin/team')[0]['members'], 'Deleted teammate is still listed')
            checks.append('team_contacts_survive_restart_and_remain_editable_and_removable')

            # Both persisted roles must authenticate after the actual container
            # restart; the operator can view cameras/map but cannot administer.
            for username, expected_role in (('shift_operator', 'operator'), ('shift_admin', 'admin')):
                restored_login, _ = api.json('/api/login', method='POST', auth=False,
                    payload={'username': username, 'password': named_passwords[username]})
                issued_tokens.append(restored_login['token'])
                require(restored_login['role'] == expected_role
                        and restored_login['user']['id'] == named_users[username]['id'],
                        'Named identity/role did not survive container restart')
                if expected_role == 'operator':
                    operator_token = restored_login['token']
                else:
                    api.token = restored_login['token']
            operator_headers = {'Authorization': 'Bearer ' + operator_token}
            api.request('/api/me', auth=False, headers={'Authorization': 'Bearer ' + pre_restart_operator_token})
            named_cameras, _ = api.json('/api/cameras', auth=False, headers=operator_headers)
            named_map, _ = api.json('/api/map/cameras', auth=False, headers=operator_headers)
            require(named_cameras['total'] == named_map['total'] == len(restored['cameras']),
                    'Named operator cannot see the complete camera inventory and map')
            api.request('/api/admin/users', auth=False, headers=operator_headers, status=403)
            api.request('/api/settings', method='PUT', payload={}, auth=False, headers=operator_headers, status=403)
            require('password_hash' not in json.dumps(restored) and 'accounts' not in restored,
                    'Public settings disclosed managed account storage')
            checks.append('named_roles_survive_container_restart_with_camera_map_access_and_admin_boundaries')

            users, user_headers = api.json('/api/admin/users')
            target = next(item for item in users['users'] if item['username'] == 'shift_operator')
            reset, reset_headers = api.json('/api/admin/users/' + target['id'] + '/password', method='POST',
                payload={'password': named_passwords['operator_reset'], 'version': target['version']},
                headers={'If-Match': user_headers.get('ETag')})
            for old_token in (pre_restart_operator_token, operator_token):
                api.request('/api/me', auth=False, headers={'Authorization': 'Bearer ' + old_token}, status=401)
            api.request('/api/login', method='POST', auth=False, status=401,
                payload={'username': 'shift_operator', 'password': named_passwords['shift_operator']})
            new_login, _ = api.json('/api/login', method='POST', auth=False,
                payload={'username': 'shift_operator', 'password': named_passwords['operator_reset']})
            issued_tokens.append(new_login['token'])
            reset_user = reset['user']
            api.json('/api/admin/users/' + target['id'], method='PUT',
                payload={**{key: reset_user[key] for key in ('display_name', 'role', 'version')}, 'enabled': False},
                headers={'If-Match': reset_headers.get('ETag')})
            api.request('/api/cameras', auth=False, headers={'Authorization': 'Bearer ' + new_login['token']}, status=401)
            api.request('/api/login', method='POST', auth=False, status=401,
                payload={'username': 'shift_operator', 'password': named_passwords['operator_reset']})
            for username in ('operator', 'admin'):
                api.request('/api/login', method='POST', auth=False, status=401,
                    payload={'username': username, 'password': credentials['ULYTAU_' + username.upper() + '_PW']})
            system, _ = api.json('/api/system')
            require(not any(system['notification_channels'].values()) and not system['notifications'],
                    'Account acceptance checks unexpectedly enabled external delivery')
            checks.append('container_password_reset_and_disable_revoke_tokens_without_env_fallback_or_external_sends')
        except Exception:
            print("Completed installation checks: " + ", ".join(checks), file=sys.stderr)
            # Restrict diagnostics to application logs, redacting generated
            # values. Never dump .env, docker inspect, or a request/token object.
            logs = docker("logs", "--tail", "60", container, check=False).stderr
            for value in [credentials.get(name, "") for name in (
                    "ULYTAU_SECRET", "ULYTAU_ADMIN_PW", "ULYTAU_OPERATOR_PW", "ULYTAU_INSPECTOR_PW")] + list(named_passwords.values()) + issued_tokens:
                if value:
                    logs = logs.replace(value, "[REDACTED]")
            if api and api.token:
                logs = logs.replace(api.token, "[REDACTED]")
            if logs:
                print(logs[-8000:], file=sys.stderr)
            raise
        finally:
            docker("rm", "--force", container, check=False)
    print(json.dumps({"result": "passed", "checks": checks, "cv_models_tested": False,
                      "external_notifications_sent": False}, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="ulytau-api-ci")
    args = parser.parse_args()
    try:
        run(args.image)
    except Exception as error:
        message = str(error) if isinstance(error, RuntimeError) else type(error).__name__
        print("Docker installation check failed: " + message, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
