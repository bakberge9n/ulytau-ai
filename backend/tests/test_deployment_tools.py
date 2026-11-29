"""Data-preserving instance tools with temporary local storage only."""
import json
import sqlite3
from pathlib import Path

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
