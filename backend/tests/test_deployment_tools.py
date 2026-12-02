"""Data-preserving instance tools with temporary local storage only."""
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.backup_instance import create_backup
from scripts.run_service import load_env


def source_database(tmp_path):
    source = tmp_path / 'source.db'
    c = sqlite3.connect(source)
    c.execute('PRAGMA journal_mode=WAL')
    c.execute('CREATE TABLE violations (id INTEGER, shot_detect TEXT, shot_fix TEXT)')
    frames = tmp_path / 'frames'
    frames.mkdir(exist_ok=True)
    shot = frames / 'test.jpg'
    shot.write_bytes(b'fixture-evidence')
    c.execute('INSERT INTO violations VALUES (?, ?, ?)', (42, str(shot), None))
    c.commit()
    return c, source, frames, shot


def test_backup_reads_committed_wal_and_copies_referenced_evidence(tmp_path, app_state):
    writer, source, frames, shot = source_database(tmp_path)
    try:
        assert Path(str(source) + '-wal').is_file()
        destination = tmp_path / 'backup'
        manifest = create_backup(destination, database=source, frames=frames,
                                 configuration=app_state.config_path)
        assert manifest['complete']
        assert not manifest['env_included']
        assert (destination / 'frames/test.jpg').read_bytes() == shot.read_bytes()
        with sqlite3.connect(destination / 'ulytau.db') as restored:
            assert restored.execute('SELECT id FROM violations').fetchall() == [(42,)]
            assert restored.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        writer.execute('DELETE FROM violations')
        writer.commit()
        with sqlite3.connect(destination / 'ulytau.db') as restored:
            assert restored.execute('SELECT COUNT(*) FROM violations').fetchone()[0] == 1
    finally:
        writer.close()


def test_existing_backup_is_never_overwritten(tmp_path, app_state):
    writer, source, frames, _ = source_database(tmp_path)
    destination = tmp_path / 'backup'
    destination.mkdir()
    sentinel = destination / 'sentinel'
    sentinel.write_text('keep')
    try:
        with pytest.raises(FileExistsError):
            create_backup(destination, database=source, frames=frames)
        assert sentinel.read_text() == 'keep'
        assert not (destination / 'ulytau.db').exists()
    finally:
        writer.close()


def test_backup_and_restore_release_sqlite_handles_before_return(tmp_path, app_state, monkeypatch):
    from scripts.restore_instance import restore_backup

    writer, source, frames, _ = source_database(tmp_path)
    writer.close()
    connect = sqlite3.connect
    opened = []

    def track_connection(*args, **kwargs):
        connection = connect(*args, **kwargs)
        opened.append(connection)
        return connection

    monkeypatch.setattr(sqlite3, 'connect', track_connection)
    backup = tmp_path / 'backup'
    restored = tmp_path / 'restored'
    try:
        assert create_backup(backup, database=source, frames=frames,
                             configuration=app_state.config_path)['complete']
        assert len(opened) == 2
        for connection in opened:
            with pytest.raises(sqlite3.ProgrammingError, match='closed'):
                connection.execute('SELECT 1')

        assert restore_backup(backup, restored)['restored']
        assert len(opened) == 3
        with pytest.raises(sqlite3.ProgrammingError, match='closed'):
            opened[-1].execute('SELECT 1')
    finally:
        for connection in opened:
            connection.close()


def test_zone_visit_backup_and_restore_remap_both_frames(tmp_path, app_state):
    from contextlib import closing
    from backend.app import db
    from scripts.restore_instance import restore_backup

    shots = [app_state.frames / name for name in ('enter.jpg', 'exit.jpg')]
    for shot in shots:
        shot.write_bytes(shot.name.encode())
    db.insert('zone_visits', {'camera_id': 'CAM-01', 'zone_id': '1', 'zone': 'Test', 'first_seen_t': 10,
                             'departed_t': 13, 'exit_frame_t': 14, 'state': 'departed',
                             'shot_in': str(shots[0]), 'shot_out': str(shots[1])})
    backup, restored = tmp_path / 'backup-visit', tmp_path / 'restored-visit'
    result = create_backup(backup, database=app_state.db_path, frames=app_state.frames,
                           configuration=app_state.config_path)
    assert result['complete'] and len(result['evidence']) == 2
    assert restore_backup(backup, restored)['evidence_files'] == 2
    with closing(sqlite3.connect(restored / 'data' / 'ulytau.db')) as conn:
        inward, outward = conn.execute('SELECT shot_in,shot_out FROM zone_visits').fetchone()
    assert [Path(inward).read_bytes(), Path(outward).read_bytes()] == [b'enter.jpg', b'exit.jpg']
    assert Path(inward).parent == Path(outward).parent == restored / 'data' / 'frames'


def test_missing_evidence_is_reported_as_incomplete(tmp_path, app_state):
    writer, source, frames, shot = source_database(tmp_path)
    shot.unlink()
    try:
        manifest = create_backup(tmp_path / 'backup', database=source, frames=frames)
        assert not manifest['complete']
        assert len(manifest['missing_evidence']) == 1
    finally:
        writer.close()


def test_backup_never_copies_paths_outside_evidence_root(tmp_path, app_state):
    writer, source, frames, _ = source_database(tmp_path)
    secret = tmp_path / 'secret.txt'
    secret.write_text('do not copy')
    writer.execute('UPDATE violations SET shot_fix=?', (str(secret),))
    writer.commit()
    try:
        destination = tmp_path / 'backup'
        manifest = create_backup(destination, database=source, frames=frames)
        assert not manifest['complete']
        assert not (destination / 'secret.txt').exists()
        assert 'do not copy' not in (destination / 'manifest.json').read_text()
    finally:
        writer.close()


def test_env_loader_does_not_evaluate_shell_expressions(tmp_path, monkeypatch):
    path = tmp_path / 'instance.env'
    path.write_text('ULYTAU_TEST_LITERAL="$(not-a-command) ${unchanged}"\n')
    monkeypatch.delenv('ULYTAU_TEST_LITERAL', raising=False)
    load_env(path)
    import os
    assert os.environ['ULYTAU_TEST_LITERAL'] == '$(not-a-command) ${unchanged}'


def test_env_loader_rejects_duplicates_without_partial_changes(tmp_path, monkeypatch):
    path = tmp_path / 'instance.env'
    path.write_text('ULYTAU_TEST_LITERAL=first\nULYTAU_TEST_LITERAL=second\n')
    monkeypatch.setenv('ULYTAU_TEST_LITERAL', 'original')
    with pytest.raises(ValueError, match='Duplicate'):
        load_env(path)
    import os
    assert os.environ['ULYTAU_TEST_LITERAL'] == 'original'


def test_restore_to_new_location_rewrites_evidence_refs_and_preserves_rows(tmp_path, app_state):
    from scripts.restore_instance import restore_backup
    writer, source, frames, _ = source_database(tmp_path)
    try:
        backup = tmp_path / 'backup'
        create_backup(backup, database=source, frames=frames)
        target = tmp_path / 'restored'
        result = restore_backup(backup, target)
        assert result['restored'] and not result['credentials_restored']
        with sqlite3.connect(target / 'data/ulytau.db') as restored:
            ident, path = restored.execute('SELECT id, shot_detect FROM violations').fetchone()
        assert ident == 42
        assert Path(path) == target / 'data/frames/test.jpg'
        assert Path(path).read_bytes() == b'fixture-evidence'
        assert not (target / '.env').exists()
    finally:
        writer.close()


def test_restore_rejects_tampered_backup_before_creating_destination(tmp_path, app_state):
    from scripts.restore_instance import restore_backup
    writer, source, frames, _ = source_database(tmp_path)
    try:
        backup = tmp_path / 'backup'
        create_backup(backup, database=source, frames=frames)
        (backup / 'frames/test.jpg').write_bytes(b'changed')
        target = tmp_path / 'restored'
        with pytest.raises(ValueError, match='checksum'):
            restore_backup(backup, target)
        assert not target.exists()
    finally:
        writer.close()


def test_restore_can_remap_paths_for_container_volume(tmp_path, app_state):
    from scripts.restore_instance import restore_backup
    writer, source, frames, _ = source_database(tmp_path)
    try:
        backup = tmp_path / 'backup'
        create_backup(backup, database=source, frames=frames)
        target = tmp_path / 'restored'
        restore_backup(backup, target, stored_frames_root='/app/data/frames')
        with sqlite3.connect(target / 'data/ulytau.db') as restored:
            assert restored.execute('SELECT shot_detect FROM violations').fetchone()[0] == '/app/data/frames/test.jpg'
        assert (target / 'data/frames/test.jpg').is_file()
    finally:
        writer.close()


def test_restore_preserves_review_and_relocates_queued_attachment(tmp_path, app_state):
    from PIL import Image
    from backend.app import cases, config, db
    from backend.app.notify import outbox
    from scripts.restore_instance import restore_backup
    first, second = app_state.frames / 'first.jpg', app_state.frames / 'second.jpg'
    Image.new('RGB', (40, 24), (20, 30, 40)).save(first)
    Image.new('RGB', (40, 24), (30, 40, 50)).save(second)
    raw = config.raw_settings()
    raw['notifications'].update(telegram_enabled=True, recipients={'telegram': [
        {'id': 'synthetic', 'label': 'Synthetic team', 'target': '-100123456789',
         'topics': ['violations'], 'enabled': True}]})
    config.save(raw)
    identifier = db.insert('violations', dict(plate='689 BAK 20', plate_valid=1, conf=.95,
        gate='auto', status='fixed', camera_id='CAM-01', address='Synthetic address',
        zone='Synthetic zone', detected_t=100, fixed_t=160, shot_detect=str(first),
        shot_fix=str(second), hour=0, created_at=100))
    cases.review(identifier, action='confirm', actor='inspector', plate='689 BAK 20',
                 note='Проверены оба этапа', expected_version=0, now=200)
    outbox.enqueue('violations', identifier)
    old_job = db.query('SELECT * FROM notification_jobs')[0]
    backup, target = tmp_path / 'reviewed-backup', tmp_path / 'reviewed-restored'
    create_backup(backup, database=app_state.db_path, frames=app_state.frames,
                  configuration=app_state.config_path)
    result = restore_backup(backup, target)
    assert result['reviews'] == {'revalidated': 1, 'needs_review': 0}
    with sqlite3.connect(target / 'data' / 'ulytau.db') as restored:
        restored.row_factory = sqlite3.Row
        job = dict(restored.execute('SELECT * FROM notification_jobs').fetchone())
        review = dict(restored.execute('SELECT * FROM violation_reviews').fetchone())
        assert Path(job['image_path']) == target / 'data' / 'frames' / 'second.jpg'
        assert Path(job['image_path']).read_bytes() == second.read_bytes()
        for field in ('recipient_target', 'recipient_key', 'status', 'attempts', 'text'):
            assert job[field] == old_job[field]
        assert review['actor'] == 'inspector' and review['reviewed_t'] == 200
        assert review['version'] == 2
        assert restored.execute('SELECT COUNT(*) FROM violation_review_history').fetchone()[0] == 2


@pytest.fixture(scope='module')
def backup_accounts_store():
    from backend.app import accounts
    return accounts.build_initial_store([accounts.CreateIn(username='backup_admin', display_name='Администратор копии',
        role='admin', password='backup-only-password#35')])


def test_backup_records_checksum_of_exact_private_config_bytes(tmp_path, app_state, backup_accounts_store):
    import hashlib
    writer, source, frames, _ = source_database(tmp_path)
    raw = json.loads(app_state.config_path.read_bytes())
    raw['accounts'] = backup_accounts_store
    raw['notifications']['telegram_bot_token'] = 'ENV:SYNTHETIC_TOKEN_FOR_BACKUP'
    app_state.config_path.write_text(json.dumps(raw), encoding='utf-8')
    try:
        backup = tmp_path / 'backup'
        manifest = create_backup(backup, database=source, frames=frames, configuration=app_state.config_path)
        copied = (backup / 'settings.json').read_bytes()
        assert manifest['schema'] == 2
        assert manifest['configuration_sha256'] == hashlib.sha256(copied).hexdigest()
        assert manifest['account_hashes_included'] is True
        assert manifest['env_included'] is False
        assert copied == app_state.config_path.read_bytes()
        assert b'ENV:SYNTHETIC_TOKEN_FOR_BACKUP' in copied
        assert b'backup-only-password#35' not in copied
        assert 'password_hash' not in json.dumps(manifest)
    finally:
        writer.close()


@pytest.mark.parametrize('tampering', ['changed_configuration', 'missing_checksum', 'wrong_account_metadata'])
def test_restore_checks_private_configuration_before_creating_destination(tmp_path, app_state, tampering):
    from scripts.restore_instance import restore_backup
    writer, source, frames, _ = source_database(tmp_path)
    try:
        backup = tmp_path / 'backup'
        create_backup(backup, database=source, frames=frames, configuration=app_state.config_path)
        manifest_path = backup / 'manifest.json'
        manifest = json.loads(manifest_path.read_bytes())
        if tampering == 'changed_configuration':
            raw = json.loads((backup / 'settings.json').read_bytes())
            raw['unexpected'] = 'changed after backup'
            (backup / 'settings.json').write_text(json.dumps(raw), encoding='utf-8')
        elif tampering == 'missing_checksum':
            manifest.pop('configuration_sha256')
        else:
            manifest['account_hashes_included'] = True
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
        target = tmp_path / 'restored'
        with pytest.raises(ValueError, match='checksum|metadata'):
            restore_backup(backup, target)
        assert not target.exists()
    finally:
        writer.close()


def test_restored_accounts_keep_passwords_ids_and_history_but_revoke_old_sessions(tmp_path, app_state, backup_accounts_store, monkeypatch):
    import copy
    from backend.app import auth, config
    from scripts.restore_instance import restore_backup
    writer, source, frames, _ = source_database(tmp_path)
    raw = config.raw_settings()
    raw['accounts'] = copy.deepcopy(backup_accounts_store)
    raw['accounts']['deleted_usernames'] = ['retired_staff']
    config.save(raw)
    old_identity = auth.identity('backup_admin')
    old_token = auth.issue_token('backup_admin')
    old_hash = raw['accounts']['users'][0]['password_hash']
    try:
        backup = tmp_path / 'backup'
        create_backup(backup, database=source, frames=frames, configuration=app_state.config_path)
        target = tmp_path / 'restored'
        result = restore_backup(backup, target)
        assert result['credentials_restored'] is True
        assert result['account_hashes_restored'] is True
        assert result['environment_credentials_restored'] is False
        assert result['account_sessions_revoked'] == 1
        assert result['notifications_started'] is False
        assert not (target / '.env').exists()
        restored_config = target / 'config' / 'settings.json'
        restored = json.loads(restored_config.read_bytes())
        assert restored['accounts']['users'][0]['password_hash'] == old_hash
        assert restored['accounts']['deleted_usernames'] == ['retired_staff']
        assert restored['accounts']['audit'] == raw['accounts']['audit']
        # Keep the same signing key: generation rotation must be sufficient even
        # if an administrator deliberately reuses the old protected .env file.
        monkeypatch.setattr(config, '_CONFIG_PATH', restored_config)
        assert auth.verify('backup_admin', 'backup-only-password#35')
        assert auth.identity('backup_admin')['id'] == old_identity['id']
        assert auth.identity('backup_admin')['version'] == old_identity['version'] + 1
        assert auth.decode(old_token) is None
        assert auth.decode(auth.issue_token('backup_admin')) is not None
    finally:
        writer.close()


def test_restore_removes_legacy_session_bridges(tmp_path, app_state, monkeypatch):
    from backend.app import accounts, auth, config
    from scripts.restore_instance import restore_backup
    old_token = auth.issue_token('admin')
    claims = auth.decode(old_token)
    identity = auth.identity('admin')
    accounts.update(identity['id'], accounts.UpdateIn(display_name='Администратор после переноса', role='admin', enabled=True, version=1),
                    config.raw_settings_snapshot()[1], claims)
    assert auth.decode(old_token) is not None
    assert any(user.get('legacy_session') for user in config.raw_settings()['accounts']['users'])
    writer, source, frames, _ = source_database(tmp_path)
    try:
        backup, target = tmp_path / 'backup', tmp_path / 'restored'
        create_backup(backup, database=source, frames=frames, configuration=app_state.config_path)
        restore_backup(backup, target)
        monkeypatch.setattr(config, '_CONFIG_PATH', target / 'config/settings.json')
        assert all('legacy_session' not in user for user in config.raw_settings()['accounts']['users'])
        assert auth.decode(old_token) is None
        assert auth.verify('admin', 'admin-test')
    finally:
        writer.close()


def test_legacy_manifest_still_restores_pre_account_configuration(tmp_path, app_state):
    from scripts.restore_instance import restore_backup
    writer, source, frames, _ = source_database(tmp_path)
    try:
        backup, target = tmp_path / 'backup', tmp_path / 'restored'
        create_backup(backup, database=source, frames=frames, configuration=app_state.config_path)
        manifest_path = backup / 'manifest.json'
        manifest = json.loads(manifest_path.read_bytes())
        manifest.update(schema=1)
        manifest.pop('configuration_sha256')
        manifest.pop('account_hashes_included')
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
        result = restore_backup(backup, target)
        assert result['restored'] and not result['account_hashes_restored']
        assert (target / 'config/settings.json').read_bytes() == app_state.config_path.read_bytes()
    finally:
        writer.close()


def test_legacy_manifest_cannot_smuggle_unchecksummed_accounts(tmp_path, app_state, backup_accounts_store):
    from scripts.restore_instance import restore_backup
    writer, source, frames, _ = source_database(tmp_path)
    try:
        backup, target = tmp_path / 'backup', tmp_path / 'restored'
        create_backup(backup, database=source, frames=frames, configuration=app_state.config_path)
        manifest_path = backup / 'manifest.json'
        manifest = json.loads(manifest_path.read_bytes())
        manifest.update(schema=1)
        manifest.pop('configuration_sha256')
        manifest.pop('account_hashes_included')
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
        raw = json.loads((backup / 'settings.json').read_bytes())
        raw['accounts'] = backup_accounts_store
        (backup / 'settings.json').write_text(json.dumps(raw), encoding='utf-8')
        with pytest.raises(ValueError, match='Legacy backup cannot restore managed accounts'):
            restore_backup(backup, target)
        assert not target.exists()
    finally:
        writer.close()


def test_fresh_initialization_does_not_clone_working_instance(tmp_path, monkeypatch, backup_accounts_store):
    from scripts import init_instance
    template = tmp_path / 'template'
    (template / 'config').mkdir(parents=True)
    original = {'accounts': backup_accounts_store, 'zones': [{'id': 'private-zone'}],
                'notifications': {'telegram_chat_id': '123'},
                'cameras': [{'id': 'PRIVATE', 'stream_url': 'rtsp://private.invalid/live'}]}
    (template / 'config/settings.json').write_text(json.dumps(original), encoding='utf-8')
    monkeypatch.setattr(init_instance, 'PROJECT_ROOT', template)
    target = tmp_path / 'fresh'
    init_instance.initialize(target, 'http://127.0.0.1:8000')
    initialized = json.loads((target / 'config/settings.json').read_bytes())
    assert 'accounts' not in initialized
    assert initialized['zones'] == []
    assert initialized['notifications'] == dict(telegram_enabled=False, gmail_enabled=False,
                                                email_enabled=False, whatsapp_enabled=False)
    assert [item['stream_url'] for item in initialized['cameras']] == ['ENV:CAM01_SOURCE', 'ENV:CAM02_SOURCE']
    assert not initialized['cameras'][1]['enabled']
    assert json.loads((template / 'config/settings.json').read_bytes()) == original


def test_preflight_matches_live_worker_and_first_frame_modes(app_state, tmp_path, monkeypatch):
    from scripts.preflight import inspect

    monkeypatch.setenv('ULYTAU_RUNTIME', str(tmp_path / 'runtime'))
    camera = app_state.settings['cameras'][0]
    camera_id = camera['id']
    camera['stream_url'] = 'ENV:TEST_CAMERA_SOURCE'
    app_state.settings['zones'] = []
    app_state.config_path.write_text(json.dumps(app_state.settings), encoding='utf-8')
    monkeypatch.setenv('TEST_CAMERA_SOURCE', 'rtsp://user:secret@camera.invalid/live')
    preview = inspect(camera_id=camera_id, require_live=True, preview_only=True)
    assert preview['ok'] and not preview['camera_connection_tested']
    assert 'secret' not in json.dumps(preview)
    live = inspect(camera_id=camera_id, require_live=True)
    assert not live['ok'] and any(item['check'] == 'camera_configuration' and not item['ok'] for item in live['checks'])
    monkeypatch.setenv('TEST_CAMERA_SOURCE', str(tmp_path / 'recording.mp4'))
    wrong_source = inspect(camera_id=camera_id, require_live=True, preview_only=True)
    assert not wrong_source['ok']


@pytest.mark.parametrize("turn_ip,tls_port,expected", [
    ("8.8.4.4", 5349, 0),
    ("1.1.1.1", 443, 0),
    ("8.8.4.4", 443, 2),
    ("100.64.1.10", 5349, 2),
])
def test_prepare_phone_turn_config(tmp_path, turn_ip, tls_port, expected):
    import os
    import subprocess
    import sys

    script = Path(__file__).resolve().parents[2] / "scripts/prepare_phone_turn.py"
    target = tmp_path / "private"
    command = [sys.executable, str(script), "--directory", str(target), "--media-ip", "8.8.4.4",
               "--turn-ip", turn_ip, "--turn-host", "relay.example.org", "--certificate",
               "/etc/tls/fullchain.pem", "--private-key", "/etc/tls/key.pem", "--tls-port", str(tls_port)]
    result = subprocess.run(command, capture_output=True, text=True, timeout=15)
    assert result.returncode == expected
    if expected:
        assert not target.exists()
        return
    turn_path = target / "turnserver.private.conf"
    media_path = target / "mediamtx.private.yml"
    turn_text = turn_path.read_text(encoding="utf-8")
    media = media_path.read_text(encoding="utf-8")
    directives = set(turn_text.splitlines())
    secret = next(line.split("=", 1)[1] for line in directives if line.startswith("static-auth-secret="))
    assert secret and secret not in result.stdout and secret not in result.stderr
    assert {"use-auth-secret", "no-cli", "no-tcp-relay", "allowed-peer-ip=8.8.4.4",
            "denied-peer-ip=0.0.0.0-255.255.255.255", f"listening-ip={turn_ip}"} <= directives
    assert "webrtcLocalUDPAddress: 8.8.4.4:8189" in media and "webrtcIPsFromInterfaces: false" in media
    ice = json.loads(media.split("webrtcICEServers2: ", 1)[1])
    assert [entry["url"] for entry in ice] == [
        "stun:relay.example.org:3478", "turn:relay.example.org:3478?transport=udp",
        "turn:relay.example.org:3478?transport=tcp", f"turns:relay.example.org:{tls_port}?transport=tcp"]
    assert all(entry["clientOnly"] for entry in ice)
    assert all(entry["username"] == "AUTH_SECRET" and entry["password"] == secret for entry in ice[1:])
    if os.name != "nt":
        assert turn_path.stat().st_mode & 0o777 == media_path.stat().st_mode & 0o777 == 0o600
    assert subprocess.run(command, capture_output=True, timeout=15).returncode == 2
    assert turn_path.read_text(encoding="utf-8") == turn_text


@pytest.mark.parametrize('url, expected', [('http://127.0.0.1:8000', False),
                                           ('http://guard.example/', False),
                                           ('https://guard.example/guard', False),
                                           ('https://guard.example/', True)])
def test_defense_preflight_requires_operator_origin(app_state, tmp_path, monkeypatch, url, expected):
    from scripts.preflight import inspect

    monkeypatch.setenv('ULYTAU_RUNTIME', str(tmp_path / 'runtime'))
    monkeypatch.setenv('ULYTAU_PUBLIC_URL', url)
    result = inspect(require_public_url=True)
    assert next(item for item in result['checks'] if item['check'] == 'operator_url')['ok'] is expected


@pytest.mark.parametrize('enabled, origin, web_port, expected', [
    ('0', 'https://guard.example', '8889', False),
    ('1', 'http://guard.example', '8889', False),
    ('1', 'https://guard.example', '8554', False),
    ('1', 'https://guard.example', '8889', True),
])
def test_preflight_requires_enabled_phone_settings(tmp_path, monkeypatch, enabled, origin, web_port, expected):
    from scripts.preflight import inspect

    monkeypatch.setenv('ULYTAU_RUNTIME', str(tmp_path / 'runtime'))
    monkeypatch.setenv('ULYTAU_PHONE_ENABLED', enabled)
    monkeypatch.setenv('ULYTAU_PUBLIC_URL', origin)
    monkeypatch.setenv('ULYTAU_PHONE_WEBRTC_PORT', web_port)
    monkeypatch.setenv('ULYTAU_PHONE_RTSP_PORT', '8554')

    result = inspect(require_phone_cameras=True)
    checks = {item['check']: item['ok'] for item in result['checks']}
    assert checks['phone_configuration'] is expected
    assert ('phone_camera_sources' in checks) is expected
    assert result['ok'] is expected and not result['camera_connection_tested']


def test_preflight_detects_stale_registered_phone_rtsp_port(app_state, tmp_path, monkeypatch):
    from backend.app import phone_media
    from scripts.preflight import inspect

    monkeypatch.setenv('ULYTAU_RUNTIME', str(tmp_path / 'runtime'))
    monkeypatch.setenv('ULYTAU_PHONE_ENABLED', '1')
    monkeypatch.setenv('ULYTAU_PUBLIC_URL', 'https://guard.example')
    monkeypatch.setenv('ULYTAU_PHONE_WEBRTC_PORT', '8889')
    monkeypatch.setenv('ULYTAU_PHONE_RTSP_PORT', '8554')
    phone_media.create_invite('operator', 'Phone acceptance camera')
    assert inspect(require_phone_cameras=True)['ok']

    monkeypatch.setenv('ULYTAU_PHONE_RTSP_PORT', '8555')
    result = inspect(require_phone_cameras=True)
    assert not result['ok']
    assert {item['check'] for item in result['checks'] if not item['ok']} == {'phone_camera_sources'}
    assert 'rtsp://' not in json.dumps(result)
    assert not result['camera_connection_tested']


@pytest.mark.parametrize('evidence_free_mib, expected', [(1024, True), (1023, False), (None, False)])
def test_preflight_checks_evidence_disk_separately_from_database(app_state, tmp_path, monkeypatch,
                                                               evidence_free_mib, expected):
    from scripts import preflight

    monkeypatch.setenv('ULYTAU_RUNTIME', str(tmp_path / 'runtime'))

    def disk_usage(path):
        if path == app_state.frames.resolve():
            if evidence_free_mib is None:
                raise OSError('Could not inspect evidence volume')
            return SimpleNamespace(free=evidence_free_mib * 1024 * 1024)
        assert path == app_state.db_path.parent.resolve()
        return SimpleNamespace(free=2048 * 1024 * 1024)

    monkeypatch.setattr(preflight, 'shutil', SimpleNamespace(disk_usage=disk_usage))
    result = preflight.inspect()
    assert result['ok'] is expected
    checks = {item['check']: item for item in result['checks']}
    assert checks['free_disk']['ok']
    assert checks['free_disk:frames']['ok'] is expected


def test_defense_preflight_requires_enabled_route_for_violation_topic(app_state, tmp_path, monkeypatch):
    from scripts.preflight import inspect

    monkeypatch.setenv('ULYTAU_RUNTIME', str(tmp_path / 'runtime'))
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN', '123456:synthetic')
    recipient = {'id': 'test-route', 'label': 'Test', 'target': '123456789', 'enabled': True,
                 'topics': ['camera_offline']}
    app_state.settings['notifications'] = {'telegram_enabled': True, 'recipients': {'telegram': [recipient]}}
    app_state.config_path.write_text(json.dumps(app_state.settings), encoding='utf-8')
    result = inspect(require_violation_notifications=True)
    assert not next(item for item in result['checks'] if item['check'] == 'violation_notifications')['ok']
    recipient['topics'].append('violations')
    app_state.config_path.write_text(json.dumps(app_state.settings), encoding='utf-8')
    result = inspect(require_violation_notifications=True)
    assert next(item for item in result['checks'] if item['check'] == 'violation_notifications')['ok']


def test_preflight_does_not_accept_unavailable_explicit_gpu_detector(tmp_path, monkeypatch):
    from backend.app.pipeline import alpr
    from scripts import preflight

    monkeypatch.setenv("ULYTAU_RUNTIME", str(tmp_path / "runtime"))
    monkeypatch.setenv("ULYTAU_PLATE_DETECTOR", "rtdetr-openvino-gpu")

    def unavailable():
        raise RuntimeError("RT-DETR did not initialize on the OpenVINO GPU")

    monkeypatch.setattr(alpr, "PlateRecognizer", unavailable)
    result = preflight.inspect(cv=True)
    check = next(item for item in result["checks"] if item["check"] == "plate_detector_configuration")
    assert not result["ok"] and not check["ok"]
    assert "OpenVINO GPU" in check["detail"]


def test_production_cv_preflight_rejects_unprepared_stock_cache_but_allows_preview(tmp_path, monkeypatch):
    from scripts import preflight

    monkeypatch.setenv("ULYTAU_ENV", "production")
    monkeypatch.setenv("ULYTAU_PLATE_DETECTOR", "yolov9")
    monkeypatch.setenv("ULYTAU_MODELS", str(tmp_path / "no-models"))
    monkeypatch.setenv("ULYTAU_RUNTIME", str(tmp_path / "runtime"))
    monkeypatch.delenv("ULYTAU_VEHICLE_WEIGHTS", raising=False)
    result = preflight.inspect(cv=True)
    check = next(item for item in result["checks"] if item["check"] == "plate_detector_configuration")
    assert not result["ok"] and not check["ok"]
    assert "yolo11n.pt" in check["detail"] and str(tmp_path) not in check["detail"]
    preview = preflight.inspect(preview_only=True)
    assert all(item["check"] != "plate_detector_configuration" for item in preview["checks"])


def test_initialization_preserves_existing_restored_accounts(tmp_path, backup_accounts_store):
    from scripts import init_instance
    target = tmp_path / 'restored'
    (target / 'config').mkdir(parents=True)
    raw = {'accounts': backup_accounts_store, 'zones': [], 'notifications': {}}
    config_path = target / 'config/settings.json'
    config_path.write_text(json.dumps(raw), encoding='utf-8')
    original = config_path.read_bytes()
    init_instance.initialize(target, 'http://127.0.0.1:8000')
    assert config_path.read_bytes() == original
