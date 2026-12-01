"""Synthetic source records exercise durable review and multi-camera grouping."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import threading

from PIL import Image
import pytest

from backend.app import cases, db


@pytest.fixture
def event_factory(app_state):
    assert db.conn().execute("SELECT 1 FROM sqlite_master WHERE name='violation_reviews'").fetchone(), \
        'Production DB initialization must install the review schema'
    serial = 0

    def create(*, camera='CAM-01', plate='689 BAK 20', status='fixed', detected=100., fixed=160., **changes):
        nonlocal serial
        serial += 1
        first = app_state.frames / f'case-{serial}-first.jpg'
        second = app_state.frames / f'case-{serial}-second.jpg'
        Image.new('RGB', (40, 24), (20, 50, 80)).save(first)
        Image.new('RGB', (40, 24), (30, 60, 90)).save(second)
        data = dict(plate=plate, plate_valid=1, conf=.93, gate='auto', status=status,
                    camera_id=camera, zone='Синтетическая зона', address='Синтетический адрес',
                    detected_t=detected, fixed_t=fixed, cleared_t=None, shot_detect=str(first),
                    shot_fix=str(second), hour=0, created_at=detected, review_reason='')
        data.update(changes)
        return db.insert('violations', data)
    return create


def confirm(vid, *, plate='689 BAK 20', version=0, actor='inspector'):
    return cases.review(vid, action='confirm', plate=plate, actor=actor,
                        note='Проверены номер и оба кадра', expected_version=version, now=1000.)


def source(vid):
    return db.query('SELECT * FROM violations WHERE id=?', (vid,))[0]


def test_existing_fixed_records_require_a_real_human_decision(event_factory):
    vid = event_factory()
    assert cases.review_summary(vid)['state'] == 'pending'
    assert cases.review_summary(vid)['version'] == 0
    assert cases.list_cards()['items'] == []
    queue = cases.list_review_queue()
    assert queue['total'] == 1
    assert queue['items'][0]['id'] == vid
    assert queue['items'][0]['review']['complete'] is False
    assert cases.list_review_queue(q='689bak20')['items'][0]['id'] == vid
    assert cases.list_review_queue(q='689%')['items'] == []


def test_confirmation_binds_real_bytes_and_preserves_machine_ocr(event_factory):
    vid = event_factory(plate='68O BAK 20', plate_valid=0, gate='reject')
    before = source(vid)
    result = confirm(vid, plate=' 689-bak-20 ')
    assert result['state'] == 'confirmed' and result['complete'] is True
    assert result['plate'] == '689 BAK 20' and result['plate_key'] == '689BAK20'
    assert source(vid) == before
    stored = db.query('SELECT * FROM violation_reviews WHERE violation_id=?', (vid,))[0]
    for name, field in [('detected', 'shot_detect'), ('fixed', 'shot_fix')]:
        assert stored[name + '_sha256'] == hashlib.sha256(open(before[field], 'rb').read()).hexdigest()
    detail = cases.card_detail('689BAK20')
    assert detail['events'][0]['plate'] == '68O BAK 20'
    assert detail['events'][0]['review']['plate'] == '689 BAK 20'
    assert detail['events'][0]['review']['complete'] is True
    serialized = json.dumps(detail)
    assert before['shot_detect'] not in serialized and before['shot_fix'] not in serialized
    assert detail['events'][0]['shot_detect'] == f'/api/violations/{vid}/evidence/detected'
    assert db.query('SELECT action FROM audit_log') == [{'action': 'case_confirm'}]


def test_same_plate_groups_two_cameras_but_retains_every_episode(event_factory):
    vids = [event_factory(camera='CAM-A'), event_factory(camera='CAM-B'),
            event_factory(camera='CAM-A', detected=600., fixed=660.)]
    originals = [source(vid) for vid in vids]
    for vid in vids:
        confirm(vid)
    board = cases.list_cards()
    assert board['total_groups'] == 1
    card = board['items'][0]
    assert card['event_count'] == card['verified_event_count'] == 3
    assert card['camera_count'] == 2 and card['complete'] is True
    assert {event['id'] for event in card['events']} == set(vids)
    assert [source(vid) for vid in vids] == originals
    assert cases.list_cards(camera_id='CAM-B')['items'][0]['event_count'] == 1
    assert cases.list_cards(from_t=600, to_t=700)['items'][0]['event_count'] == 1


def test_distinct_exact_plates_never_fuzzy_merge(event_factory):
    first, second = event_factory(), event_factory()
    confirm(first, plate='689 BAK 20')
    confirm(second, plate='689 BAK 09')
    assert [card['plate_key'] for card in cases.list_cards()['items']] == ['689BAK09', '689BAK20']
    assert len(cases.list_cards(q='689 bak 20')['items']) == 1
    assert cases.list_cards(q='689%')['items'] == []
    with pytest.raises(cases.CaseValidationError):
        confirm(event_factory(), plate='68O BAK 20')


def test_reconfirmation_moves_only_reviewed_event_to_corrected_plate_atomically(event_factory):
    first, second = event_factory(camera='CAM-A'), event_factory(camera='CAM-B')
    originals = [source(first), source(second)]
    confirm(first)
    confirm(second)
    confirm(first, plate='689 BAK 09', version=1)
    board = cases.list_cards()
    assert {card['plate_key']: [event['id'] for event in card['events']]
            for card in board['items']} == {'689BAK09': [first], '689BAK20': [second]}
    with pytest.raises(cases.CaseConflict):
        confirm(first, version=1)
    confirm(second, plate='689 BAK 09', version=1)
    assert cases.list_cards()['total_groups'] == 1
    assert cases.list_cards()['items'][0]['event_count'] == 2
    assert [source(first), source(second)] == originals
    history = cases.review_history(first)['items']
    assert [(r['version'], r['plate_key']) for r in history] == [(2, '689BAK09'), (1, '689BAK20')]


def test_resolution_archives_one_source_without_lifetime_suppression(event_factory):
    first, second = event_factory(camera='CAM-A'), event_factory(camera='CAM-B')
    confirm(first)
    confirm(second)
    cases.review(first, action='resolve', actor='inspector', note='Материал обработан сотрудником', expected_version=1, now=1100)
    assert cases.list_cards()['items'][0]['event_count'] == 1
    cases.review(second, action='resolve', actor='inspector', note='Материал обработан сотрудником', expected_version=1, now=1101)
    assert cases.list_cards()['items'] == []
    assert cases.list_cards(scope='history')['items'][0]['event_count'] == 2
    later = event_factory(camera='CAM-C', detected=2000, fixed=2060)
    confirm(later)
    current = cases.list_cards()['items'][0]
    assert current['event_count'] == 1 and current['events'][0]['id'] == later
    assert len(db.query('SELECT id FROM violations')) == 3
    history = cases.review_history(first)
    assert [(r['version'], r['state']) for r in history['items']] == [(2, 'resolved'), (1, 'confirmed')]
    assert 'details' not in history['items'][0]


def test_rejection_does_not_rewrite_camera_record_or_release_guard(event_factory):
    vid = event_factory(status='review', fixed=None)
    db.insert('episode_guards', dict(camera_id='CAM-01', zone_id='zone', plate='689 BAK 20',
                                     box='[0,0,1,1]', violation_id=vid, updated_t=100.))
    original = source(vid)
    result = cases.review(vid, action='reject', actor='inspector', note='Неполное непрерывное наблюдение', expected_version=0)
    assert result['state'] == 'rejected'
    assert source(vid) == original
    assert db.query('SELECT COUNT(*) n FROM episode_guards')[0]['n'] == 1
    assert cases.list_review_queue()['total'] == 0
    assert cases.list_review_queue(state='rejected')['total'] == 1


@pytest.mark.parametrize('problem', ['missing', 'truncated', 'outside', 'same_file'])
def test_incomplete_or_unsafe_evidence_cannot_be_confirmed(event_factory, app_state, problem):
    vid = event_factory()
    row = source(vid)
    if problem == 'missing':
        os.unlink(row['shot_fix'])
    elif problem == 'truncated':
        with open(row['shot_fix'], 'wb') as stream:
            stream.write(b'\xff\xd8\xff')
    elif problem == 'outside':
        outside = app_state.frames.parent / 'outside.jpg'
        Image.new('RGB', (40, 24)).save(outside)
        db.update('violations', vid, {'shot_fix': str(outside)})
    else:
        db.update('violations', vid, {'shot_fix': row['shot_detect']})
    with pytest.raises(cases.CaseValidationError):
        confirm(vid)
    assert db.query('SELECT * FROM violation_reviews') == []
    assert db.query('SELECT * FROM violation_review_history') == []
    assert db.query('SELECT * FROM audit_log') == []


@pytest.mark.parametrize('change', [dict(status='detected'), dict(status='review'),
                                  dict(fixed_t=None), dict(fixed_t=100.), dict(detected_t=-1.),
                                  dict(address='', zone=''), dict(camera_id='')])
def test_source_requirements_are_not_replaced_by_a_human_click(event_factory, change):
    vid = event_factory(**change)
    with pytest.raises((cases.CaseConflict, cases.CaseValidationError)):
        confirm(vid)
    assert cases.review_summary(vid)['state'] == 'pending'


@pytest.mark.parametrize('change', [dict(address=''), dict(zone='')])
def test_source_accepts_a_camera_with_either_an_address_or_a_zone(event_factory, change):
    assert confirm(event_factory(**change))['complete'] is True


@pytest.mark.parametrize('change', ['missing', 'replace', 'touch', 'source'])
def test_changed_confirmation_is_excluded_from_verified_board_count(event_factory, change):
    vid = event_factory()
    confirm(vid)
    row = source(vid)
    if change == 'missing':
        os.unlink(row['shot_fix'])
    elif change == 'replace':
        Image.new('RGB', (40, 24), (255, 0, 0)).save(row['shot_fix'])
    elif change == 'touch':
        stat = os.stat(row['shot_fix'])
        os.utime(row['shot_fix'], ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    else:
        db.update('violations', vid, {'address': 'Изменённый адрес'})
    result = cases.list_cards()
    assert result['items'] == []
    assert result['attention'][0]['verified_event_count'] == 0
    assert result['attention'][0]['unavailable_event_count'] == 1
    assert result['attention'][0]['complete'] is False
    assert cases.card_detail('689BAK20')['events'][0]['review']['complete'] is False
    assert cases.list_review_queue(state='confirmed')['items'][0]['review']['complete'] is False


def test_remaining_intact_camera_is_visible_when_other_evidence_disappears(event_factory):
    first, second = event_factory(camera='CAM-A'), event_factory(camera='CAM-B')
    confirm(first)
    confirm(second)
    os.unlink(source(first)['shot_fix'])
    card = cases.list_cards()['items'][0]
    assert card['event_count'] == 2
    assert card['verified_event_count'] == 1 and card['unavailable_event_count'] == 1
    assert card['complete'] is False
    assert [row['id'] for row in card['events']] == [second]


def test_opened_detail_rechecks_content_even_if_metadata_were_preserved(event_factory, monkeypatch):
    vid = event_factory()
    confirm(vid)
    record = source(vid)
    saved = db.query('SELECT evidence_proof FROM violation_reviews WHERE violation_id=?', (vid,))[0]
    proofs = json.loads(saved['evidence_proof'])
    signatures = {proof['path']: proof for proof in proofs.values()}
    Image.new('RGB', (40, 24), (1, 2, 3)).save(record['shot_fix'])
    # This models an external operation able to restore filesystem metadata.
    # The details API still checks the original SHA and actual JPEG bytes.
    monkeypatch.setattr(cases, '_signature', lambda path: signatures[str(path)])
    review = cases.card_detail('689BAK20')['events'][0]['review']
    assert review['complete'] is False
    assert review['integrity_state'] == 'evidence_changed'


def test_optimistic_concurrency_keeps_one_decision_and_audit(event_factory):
    vid = event_factory()
    barrier = threading.Barrier(2)

    def decide(actor):
        barrier.wait(timeout=3)
        try:
            confirm(vid, actor=actor)
            return 'confirmed'
        except cases.CaseConflict:
            return 'conflict'
        finally:
            c = getattr(db._local, 'c', None)
            if c is not None:
                c.close()
                del db._local.c

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(decide, actor) for actor in ('inspector', 'admin')]
        assert sorted(future.result(timeout=10) for future in futures) == ['confirmed', 'conflict']
    assert len(db.query('SELECT * FROM violation_review_history')) == 1
    assert len(db.query('SELECT * FROM audit_log')) == 1
    with pytest.raises(cases.CaseConflict):
        cases.review(vid, action='resolve', actor='inspector', note='Устаревшее решение', expected_version=0)


def test_database_reopen_preserves_group_and_versions(event_factory):
    vid = event_factory()
    confirm(vid)
    db._local.c.close()
    del db._local.c
    assert cases.list_cards()['items'][0]['events'][0]['id'] == vid
    assert cases.review_summary(vid)['version'] == 1


def seed_many_from_one_reviewed_source(vid, count, *, same_plate=False):
    """Large synthetic storage fixture; per-record confirmation is tested above."""
    template = source(vid)
    review = db.query('SELECT * FROM violation_reviews WHERE violation_id=?', (vid,))[0]
    c = db.conn()
    with c:
        for index in range(count):
            new_source = dict(template, camera_id=f'CAM-{index % 250:03d}',
                              detected_t=2000. + index * 100., fixed_t=2060. + index * 100.)
            del new_source['id']
            keys = list(new_source)
            cursor = c.execute('INSERT INTO violations(' + ','.join(keys) + ') VALUES(' + ','.join('?' for _ in keys) + ')',
                               [new_source[key] for key in keys])
            new_source['id'] = cursor.lastrowid
            plate = '689 BAK 20' if same_plate else f'{index:03d} AAA 01'
            saved = dict(review, violation_id=cursor.lastrowid, plate=plate,
                         plate_key=plate.replace(' ', ''), source_fingerprint=cases._source_fingerprint(new_source))
            c.execute('INSERT INTO violation_reviews(' + ','.join(saved) + ') VALUES(' + ','.join('?' for _ in saved) + ')',
                      list(saved.values()))


def test_group_pagination_covers_more_than_500_sources_without_duplicates(event_factory):
    vid = event_factory()
    confirm(vid)
    seed_many_from_one_reviewed_source(vid, 650)
    keys, after = [], None
    while True:
        page = cases.list_cards(limit=100, after=after)
        keys.extend(item['plate_key'] for item in page['items'])
        assert page['total_groups'] == 651
        after = page['next_after']
        if after is None:
            break
    assert len(keys) == len(set(keys)) == 651
    queue = cases.list_review_queue(state='confirmed', limit=50, offset=600)
    assert queue['total'] == 651 and len(queue['items']) == 50 and queue['next_offset'] == 650


def test_large_single_plate_is_bounded_and_all_source_events_are_pageable(event_factory):
    vid = event_factory()
    confirm(vid)
    seed_many_from_one_reviewed_source(vid, 650, same_plate=True)
    page = cases.list_cards()
    card = page['items'][0]
    assert page['total_groups'] == 1 and card['event_count'] == 651
    assert card['camera_count'] == 251
    assert card['verified_event_count'] == cases.MAX_CARD_CHECKS
    assert card['unchecked_event_count'] == 651 - cases.MAX_CARD_CHECKS
    assert card['complete'] is False
    assert len(card['events']) == 3 and card['has_more_events'] is True
    tail = cases.card_detail('689BAK20', offset=600, limit=100)
    assert tail['total_events'] == 651 and len(tail['events']) == 51
    assert tail['next_offset'] is None
    assert all(event['review']['complete'] for event in tail['events'])


@pytest.mark.parametrize('params', [{'limit': 101}, {'limit': 0}, {'after': "' OR 1=1"},
                                   {'from_t': 20, 'to_t': 10}, {'from_t': float('nan')}])
def test_board_rejects_unbounded_or_invalid_requests(event_factory, params):
    event_factory()
    with pytest.raises(cases.CaseValidationError):
        cases.list_cards(**params)


def read_restored(connection, table, vid):
    key = 'id' if table == 'violations' else 'violation_id'
    cursor = connection.execute(f'SELECT * FROM {table} WHERE {key}=?', (vid,))
    return dict(zip((column[0] for column in cursor.description), cursor.fetchone()))


@pytest.fixture
def restored_copy(tmp_path):
    """Mirror the restore caller's copy-and-rewrite transaction, without sending."""
    connections = []

    def create(*, runtime_root=None):
        root = tmp_path / 'restored' / 'data' / 'frames'
        root.mkdir(parents=True)
        database = tmp_path / 'restored' / 'data' / 'ulytau.db'
        connection = sqlite3.connect(database)
        connections.append(connection)
        db.conn().backup(connection)
        mapping = {}
        for row in db.query('SELECT shot_detect,shot_fix FROM violations'):
            for old in row.values():
                if not old or old in mapping:
                    continue
                physical = root / Path(old).name
                shutil.copyfile(old, physical)
                new = str(physical) if runtime_root is None else str(PurePosixPath(runtime_root) / physical.name)
                mapping[old] = new
                for field in ('shot_detect', 'shot_fix'):
                    connection.execute(f'UPDATE violations SET {field}=? WHERE {field}=?', (new, old))
        return connection, root, mapping

    yield create
    for connection in connections:
        connection.close()


def test_trusted_native_restore_rebinds_hashes_and_preserves_human_history(event_factory, restored_copy, monkeypatch):
    first, second = event_factory(camera='CAM-A'), event_factory(camera='CAM-B')
    confirm(first, actor='inspector_alfa')
    confirm(second, actor='inspector_beta')
    cases.review(second, action='resolve', actor='admin_final', note='Материал обработан сотрудником',
                 expected_version=1, now=1100)
    old_reviews = {vid: db.query('SELECT * FROM violation_reviews WHERE violation_id=?', (vid,))[0]
                   for vid in (first, second)}
    old_history = db.query('SELECT * FROM violation_review_history ORDER BY id')
    connection, root, mapping = restored_copy()
    assert connection.row_factory is None
    result = cases.rebind_after_restore(connection, mapping, frames_root=root)
    assert result == {'revalidated': 2, 'needs_review': 0}
    assert connection.in_transaction and connection.row_factory is None
    monkeypatch.setattr(cases.config, 'frames_path', lambda: root)
    for vid in (first, second):
        restored = read_restored(connection, 'violation_reviews', vid)
        old = old_reviews[vid]
        assert restored['version'] == old['version'] + 1
        for key in ('state', 'actor', 'note', 'reviewed_t', 'resolved_t', 'plate_key', 'plate',
                    'detected_sha256', 'fixed_sha256'):
            assert restored[key] == old[key]
        assert cases._integrity(read_restored(connection, 'violations', vid), restored, full=True) == 'complete'
        human_history = connection.execute(
            'SELECT actor FROM violation_review_history WHERE violation_id=? AND version=?',
            (vid, old['version'])).fetchone()[0]
        assert human_history == old['actor']
        assert connection.execute('SELECT actor FROM violation_review_history WHERE violation_id=? AND version=?',
                                  (vid, restored['version'])).fetchone()[0] == 'system:restore'
    assert connection.execute("SELECT COUNT(*) FROM audit_log WHERE action='case_evidence_relocated'").fetchone()[0] == 2
    for expected in old_history:
        actual = connection.execute('SELECT * FROM violation_review_history WHERE id=?', (expected['id'],)).fetchone()
        assert dict(zip(expected, actual)) == expected
    connection.commit()
    # Persisted new proof also survives opening the restored database again.
    path = connection.execute('PRAGMA database_list').fetchone()[2]
    with sqlite3.connect(path) as reopened:
        restored = read_restored(reopened, 'violation_reviews', first)
        assert cases._integrity(read_restored(reopened, 'violations', first), restored, full=True) == 'complete'
    assert db.query('SELECT * FROM violation_review_history ORDER BY id') == old_history


@pytest.mark.parametrize('problem', ['changed_source', 'replaced_bytes', 'missing', 'truncated',
                                    'unmapped', 'ambiguous', 'outside', 'missing_source'])
def test_restore_never_blesses_unreviewed_source_or_evidence(event_factory, restored_copy, problem):
    vid = event_factory()
    confirm(vid)
    original = source(vid)
    # A backup may be internally consistent after bytes changed. The saved
    # human-review digest, not that backup's new checksum, is authoritative.
    if problem == 'replaced_bytes':
        Image.new('RGB', (40, 24), (250, 20, 90)).save(original['shot_fix'])
    connection, root, mapping = restored_copy()
    saved = read_restored(connection, 'violation_reviews', vid)
    physical = Path(mapping[original['shot_fix']])
    if problem == 'changed_source':
        connection.execute('UPDATE violations SET address=? WHERE id=?', ('Чужой адрес', vid))
    elif problem == 'missing':
        physical.unlink()
    elif problem == 'truncated':
        physical.write_bytes(b'\xff\xd8\xff')
    elif problem == 'unmapped':
        del mapping[original['shot_fix']]
    elif problem == 'ambiguous':
        mapping['another-original-ref.jpg'] = str(physical)
    elif problem == 'outside':
        outside = root.parent / 'outside.jpg'
        shutil.copyfile(physical, outside)
        mapping[original['shot_fix']] = str(outside)
        connection.execute('UPDATE violations SET shot_fix=? WHERE id=?', (str(outside), vid))
    elif problem == 'missing_source':
        connection.execute('DELETE FROM violations WHERE id=?', (vid,))
    assert cases.rebind_after_restore(connection, mapping, frames_root=root) == {'revalidated': 0, 'needs_review': 1}
    assert read_restored(connection, 'violation_reviews', vid) == saved
    assert connection.execute('SELECT COUNT(*) FROM violation_review_history').fetchone()[0] == 1
    assert connection.execute('SELECT COUNT(*) FROM audit_log').fetchone()[0] == 1


def test_restore_binding_is_inside_callers_rollback(event_factory, restored_copy):
    vid = event_factory()
    confirm(vid)
    original = source(vid)
    connection, root, mapping = restored_copy()
    assert cases.rebind_after_restore(connection, mapping, frames_root=root)['revalidated'] == 1
    assert read_restored(connection, 'violation_reviews', vid)['version'] == 2
    connection.rollback()
    assert read_restored(connection, 'violation_reviews', vid)['version'] == 1
    assert read_restored(connection, 'violations', vid)['shot_fix'] == original['shot_fix']
    assert connection.execute('SELECT COUNT(*) FROM violation_review_history').fetchone()[0] == 1
    assert connection.execute('SELECT COUNT(*) FROM audit_log').fetchone()[0] == 1


def test_other_runtime_restore_requires_review_without_forging_host_proof(event_factory, restored_copy):
    vid = event_factory()
    confirm(vid)
    connection, root, mapping = restored_copy(runtime_root='/app/data/frames')
    saved = read_restored(connection, 'violation_reviews', vid)
    assert cases.rebind_after_restore(connection, mapping, frames_root=root,
                                     stored_frames_root='/app/data/frames') == {'revalidated': 0, 'needs_review': 1}
    assert read_restored(connection, 'violation_reviews', vid) == saved


def test_restore_skips_legacy_databases_without_review_schema(tmp_path):
    with sqlite3.connect(':memory:') as connection:
        assert cases.rebind_after_restore(connection, {}, frames_root=tmp_path / 'absent') == {
            'revalidated': 0, 'needs_review': 0}
        assert not connection.in_transaction


def test_restore_does_not_convert_a_rejection_into_confirmation(event_factory, restored_copy):
    vid = event_factory()
    cases.review(vid, action='reject', actor='inspector', note='Номер не удалось проверить', expected_version=0)
    connection, root, mapping = restored_copy()
    saved = read_restored(connection, 'violation_reviews', vid)
    assert cases.rebind_after_restore(connection, mapping, frames_root=root) == {'revalidated': 0, 'needs_review': 0}
    assert read_restored(connection, 'violation_reviews', vid) == saved
