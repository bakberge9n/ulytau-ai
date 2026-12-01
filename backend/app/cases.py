"""Human-reviewed source events and a durable, unique-plate work queue.

One plate card groups source records; it never deletes, rewrites or suppresses a
camera's event. "Current" means still awaiting handling, not physical occupancy.
Review evidence is bound to the bytes read at confirmation. Board polls compare
source data and filesystem signatures; opened details additionally validate the
actual JPEG bytes and hashes. Neither check proves capture authenticity.
"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import time
from pathlib import Path, PurePosixPath

from . import config, db, evidence
from .pipeline.kz_plate import parse_plate


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS violation_reviews(
  violation_id INTEGER PRIMARY KEY,
  state TEXT NOT NULL CHECK(state IN ('confirmed','rejected','resolved')),
  version INTEGER NOT NULL CHECK(version > 0),
  plate_key TEXT NOT NULL DEFAULT '', plate TEXT NOT NULL DEFAULT '',
  actor TEXT NOT NULL, note TEXT NOT NULL,
  reviewed_t REAL, resolved_t REAL, updated_t REAL NOT NULL,
  source_fingerprint TEXT NOT NULL DEFAULT '',
  detected_sha256 TEXT NOT NULL DEFAULT '', fixed_sha256 TEXT NOT NULL DEFAULT '',
  evidence_proof TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_reviews_current_plate
  ON violation_reviews(state,plate_key,violation_id);
CREATE TABLE IF NOT EXISTS violation_review_history(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  violation_id INTEGER NOT NULL, version INTEGER NOT NULL,
  state TEXT NOT NULL, plate_key TEXT NOT NULL, plate TEXT NOT NULL,
  actor TEXT NOT NULL, note TEXT NOT NULL, created_t REAL NOT NULL,
  details TEXT NOT NULL,
  UNIQUE(violation_id,version)
);
CREATE INDEX IF NOT EXISTS idx_review_history_source
  ON violation_review_history(violation_id,version);
"""

MAX_CARD_PAGE = 100
MAX_EVENT_PAGE = 100
MAX_BOARD_CHECKS = 1000
MAX_CARD_CHECKS = 100
PREVIEW_EVENTS = 3
SOURCE_FIELDS = (
    'id', 'camera_id', 'address', 'zone', 'status', 'plate', 'plate_valid',
    'conf', 'gate', 'detected_t', 'fixed_t', 'shot_detect', 'shot_fix',
)
PUBLIC_SOURCE_FIELDS = (
    'id', 'camera_id', 'address', 'zone', 'status', 'plate', 'plate_valid',
    'conf', 'gate', 'detected_t', 'fixed_t', 'cleared_t', 'review_reason',
)


class CaseNotFound(ValueError):
    pass


class CaseConflict(ValueError):
    pass


class CaseValidationError(ValueError):
    pass


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _source(violation_id: int, connection=None) -> dict:
    row = (connection or db.conn()).execute('SELECT * FROM violations WHERE id=?', (violation_id,)).fetchone()
    if row is None:
        raise CaseNotFound('Карточка камеры не найдена')
    return dict(row)


def _saved_review(violation_id: int, connection=None) -> dict | None:
    row = (connection or db.conn()).execute('SELECT * FROM violation_reviews WHERE violation_id=?', (violation_id,)).fetchone()
    return dict(row) if row is not None else None


def _source_fingerprint(row: dict) -> str:
    try:
        return hashlib.sha256(_json({key: row.get(key) for key in SOURCE_FIELDS}).encode()).hexdigest()
    except (ValueError, TypeError):
        raise CaseValidationError('В исходной карточке некорректные данные') from None


def _source_requirements(row: dict) -> None:
    if row.get('status') != 'fixed':
        raise CaseConflict('Подтвердить можно только завершённую фиксацию с двумя кадрами')
    camera = row.get('camera_id')
    if not isinstance(camera, str) or not camera.strip():
        raise CaseValidationError('В карточке отсутствует идентификатор камеры')
    if not any(isinstance(row.get(key), str) and row[key].strip() for key in ('address', 'zone')):
        raise CaseValidationError('В карточке отсутствуют адрес и зона')
    detected, fixed = row.get('detected_t'), row.get('fixed_t')
    if (isinstance(detected, bool) or isinstance(fixed, bool)
            or not isinstance(detected, (int, float)) or not isinstance(fixed, (int, float))
            or not math.isfinite(detected) or not math.isfinite(fixed)
            or detected < 0 or fixed <= detected):
        raise CaseValidationError('Времена обнаружения и фиксации не подтверждают два этапа')


def _inside_evidence(stored_path: str, *, allowed_root: Path | None = None) -> Path:
    if not isinstance(stored_path, str) or not stored_path:
        raise ValueError('Missing evidence')
    candidate = Path(stored_path)
    if not candidate.is_absolute():
        candidate = config.PROJECT_ROOT / candidate
    candidate = candidate.resolve(strict=True)
    root = config.frames_path() if allowed_root is None else Path(allowed_root).resolve(strict=True)
    if not candidate.is_relative_to(root) or not candidate.is_file():
        raise ValueError('Outside evidence directory')
    return candidate


def _signature(path: Path) -> dict:
    stat = path.stat()
    return {'path': str(path), 'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns,
            'ctime_ns': stat.st_ctime_ns, 'device': stat.st_dev, 'inode': stat.st_ino}


def _proof(stored_path: str, *, allowed_root: Path | None = None) -> tuple[str, dict]:
    path = _inside_evidence(stored_path, allowed_root=allowed_root)
    before = _signature(path)
    data = (evidence.read_jpeg(str(path)) if allowed_root is None else
            evidence.read_jpeg(str(path), allowed_root=allowed_root))
    after = _signature(path)
    if before != after:
        raise ValueError('Evidence changed while reading')
    return hashlib.sha256(data).hexdigest(), after


def _integrity(row: dict, saved: dict, *, full: bool = False) -> str:
    if saved['state'] not in ('confirmed', 'resolved'):
        return 'not_applicable'
    try:
        if _source_fingerprint(row) != saved['source_fingerprint']:
            return 'source_changed'
        proof = json.loads(saved['evidence_proof'])
        for field, key in (('shot_detect', 'detected'), ('shot_fix', 'fixed')):
            path = _inside_evidence(row.get(field))
            if _signature(path) != proof[key]:
                return 'evidence_changed'
            if full:
                digest, signature = _proof(row[field])
                if digest != saved[key + '_sha256'] or signature != proof[key]:
                    return 'evidence_changed'
        return 'complete'
    except FileNotFoundError:
        return 'evidence_missing'
    except (OSError, ValueError, RuntimeError, TypeError, SyntaxError, Warning, KeyError):
        return 'evidence_unavailable'


def _summary(saved: dict | None, row: dict | None = None, *, check_integrity=False, full=False) -> dict:
    if saved is None:
        return {'state': 'pending', 'version': 0, 'plate_key': None, 'plate': None,
                'actor': None, 'note': '', 'reviewed_t': None, 'resolved_t': None,
                'updated_t': None, 'complete': False, 'integrity_state': 'not_reviewed'}
    result = {key: saved.get(key) for key in (
        'state', 'version', 'plate_key', 'plate', 'actor', 'note',
        'reviewed_t', 'resolved_t', 'updated_t',
    )}
    integrity = (_integrity(row, saved, full=full)
                 if check_integrity and row is not None else 'unchecked')
    result.update(complete=(integrity == 'complete') if integrity != 'unchecked' else None,
                  integrity_state=integrity)
    return result


def review_summary(violation_id: int, *, check_integrity: bool = False, full: bool = False) -> dict:
    saved = _saved_review(violation_id)
    row = _source(violation_id) if saved is not None and check_integrity else None
    return _summary(saved, row, check_integrity=check_integrity, full=full)


def verified_export_plate(row: dict, frames: dict[str, bytes]) -> str | None:
    saved = _saved_review(row['id'])
    if saved is None or saved['state'] not in ('confirmed', 'resolved'):
        return None
    if _source_fingerprint(row) != saved['source_fingerprint'] or any(
        not frames.get(kind) or hashlib.sha256(frames[kind]).hexdigest() != saved[kind + '_sha256']
        for kind in ('detected', 'fixed')
    ):
        raise CaseConflict('Подтверждённые материалы изменились или недоступны. Проверьте исходные кадры.')
    return saved['plate']


def _safe_event(row: dict, saved: dict | None, *, full=False) -> dict:
    result = {key: row.get(key) for key in PUBLIC_SOURCE_FIELDS}
    result['shot_detect'] = f"/api/violations/{row['id']}/evidence/detected" if row.get('shot_detect') else None
    result['shot_fix'] = f"/api/violations/{row['id']}/evidence/fixed" if row.get('shot_fix') else None
    result['review'] = _summary(saved, row, check_integrity=True, full=full)
    return result


def review(violation_id: int, *, action: str, actor: str, note: str,
           expected_version: int, plate: str | None = None, now: float | None = None) -> dict:
    """Apply one authorized human decision using optimistic concurrency.

    HTTP authorization is the caller's responsibility. No camera row, detector
    result, guard, fee or notification is modified by this decision.
    """
    if action not in ('confirm', 'reject', 'resolve'):
        raise CaseValidationError('Неизвестное действие')
    if not isinstance(actor, str) or not actor.strip() or len(actor) > 128:
        raise CaseValidationError('Не указан проверяющий')
    if not isinstance(note, str) or not 5 <= len(note.strip()) <= 1000:
        raise CaseValidationError('Добавьте пояснение от 5 до 1000 символов')
    if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 0:
        raise CaseValidationError('Требуется версия проверяемой карточки')
    timestamp = time.time() if now is None else now
    if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)) or not math.isfinite(timestamp) or timestamp < 0:
        raise CaseValidationError('Некорректное время проверки')
    parsed = None
    if action == 'confirm':
        parsed = parse_plate(plate, allow_ocr_correction=False)
        if not parsed.is_exact:
            raise CaseValidationError('Введите точный номер поддерживаемого формата KZ без подстановки символов OCR')
    elif plate is not None:
        raise CaseValidationError('Изменение номера допустимо только при подтверждении')

    connection = db.conn()
    if connection.in_transaction:
        raise CaseConflict('Другая операция ещё не завершена')
    connection.execute('BEGIN IMMEDIATE')
    try:
        row = _source(violation_id, connection)
        current = _saved_review(violation_id, connection)
        if (current['version'] if current else 0) != expected_version:
            raise CaseConflict('Карточка уже проверена в другой сессии. Обновите данные')
        if action == 'resolve' and (current is None or current['state'] != 'confirmed'):
            raise CaseConflict('Завершить обработку можно только подтверждённой карточки')
        if action == 'reject' and current is None and row.get('status') not in ('fixed', 'review'):
            raise CaseConflict('Карточка ещё не готова для проверки')

        data = dict(current or {})
        data.update(violation_id=violation_id, state={'confirm': 'confirmed', 'reject': 'rejected',
                    'resolve': 'resolved'}[action], version=expected_version + 1,
                    actor=actor.strip(), note=note.strip(), updated_t=timestamp)
        if action == 'confirm':
            _source_requirements(row)
            try:
                if _inside_evidence(row.get('shot_detect')) == _inside_evidence(row.get('shot_fix')):
                    raise ValueError('The same evidence file is used twice')
                detected_digest, detected_proof = _proof(row['shot_detect'])
                fixed_digest, fixed_proof = _proof(row['shot_fix'])
            except (OSError, ValueError, RuntimeError, TypeError, SyntaxError, Warning):
                raise CaseValidationError('Нужны два доступных корректных JPEG разных этапов') from None
            data.update(plate=parsed.normalized, plate_key=parsed.normalized.replace(' ', ''),
                        reviewed_t=timestamp, resolved_t=None, source_fingerprint=_source_fingerprint(row),
                        detected_sha256=detected_digest, fixed_sha256=fixed_digest,
                        evidence_proof=_json({'detected': detected_proof, 'fixed': fixed_proof}))
        else:
            for key in ('plate_key', 'plate', 'source_fingerprint', 'detected_sha256', 'fixed_sha256'):
                data.setdefault(key, '')
            data.setdefault('evidence_proof', '{}')
            data.setdefault('reviewed_t', None)
            data['resolved_t'] = timestamp if action == 'resolve' else None

        keys = ('violation_id', 'state', 'version', 'plate_key', 'plate', 'actor', 'note',
                'reviewed_t', 'resolved_t', 'updated_t', 'source_fingerprint',
                'detected_sha256', 'fixed_sha256', 'evidence_proof')
        connection.execute(f"INSERT INTO violation_reviews({','.join(keys)}) VALUES({','.join('?' for _ in keys)}) "
                           'ON CONFLICT(violation_id) DO UPDATE SET ' + ','.join(f'{key}=excluded.{key}' for key in keys[1:]),
                           [data[key] for key in keys])
        connection.execute('INSERT INTO violation_review_history'
                           '(violation_id,version,state,plate_key,plate,actor,note,created_t,details) VALUES(?,?,?,?,?,?,?,?,?)',
                           (violation_id, data['version'], data['state'], data['plate_key'], data['plate'],
                            data['actor'], data['note'], timestamp, _json(data)))
        connection.execute('INSERT INTO audit_log(actor,action,source_table,source_id,note,created_t) VALUES(?,?,?,?,?,?)',
                           (data['actor'], 'case_' + action, 'violations', violation_id, data['note'], timestamp))
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    return _summary(data, row, check_integrity=True)


def _pagination(limit: int, offset: int = 0, *, maximum: int = MAX_EVENT_PAGE) -> None:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= maximum:
        raise CaseValidationError(f'Размер страницы должен быть от 1 до {maximum}')
    if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 10_000_000:
        raise CaseValidationError('Некорректное смещение страницы')


def _filters(*, q='', camera_id='', from_t=None, to_t=None) -> tuple[list[str], list]:
    if not isinstance(q, str) or len(q) > 100 or not isinstance(camera_id, str) or len(camera_id) > 64:
        raise CaseValidationError('Некорректный фильтр')
    for stamp in (from_t, to_t):
        if stamp is not None and (isinstance(stamp, bool) or not isinstance(stamp, (int, float))
                                  or not math.isfinite(stamp) or not 0 <= stamp <= 253402300799):
            raise CaseValidationError('Некорректная граница периода')
    if from_t is not None and to_t is not None and from_t >= to_t:
        raise CaseValidationError('Начало периода должно быть раньше конца')
    clauses, values = [], []
    if q:
        literal = ''.join(q.upper().split()).replace('-', '')
        literal = literal.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        clauses.append("r.plate_key LIKE ? ESCAPE '\\'")
        values.append('%' + literal + '%')
    if camera_id:
        clauses.append('v.camera_id=?')
        values.append(camera_id)
    if from_t is not None:
        clauses.append('v.fixed_t>=?')
        values.append(from_t)
    if to_t is not None:
        clauses.append('v.fixed_t<?')
        values.append(to_t)
    return clauses, values


def _scope(scope: str) -> str:
    if scope == 'current':
        return "r.state='confirmed' AND v.status='fixed'"
    if scope == 'history':
        return "r.state IN ('confirmed','resolved') AND v.status='fixed'"
    raise CaseValidationError('Неизвестный раздел карточек')


def _review_rows(source_rows: list[dict]) -> dict[int, dict]:
    if not source_rows:
        return {}
    ids = [row['id'] for row in source_rows]
    result = db.query('SELECT * FROM violation_reviews WHERE violation_id IN (' + ','.join('?' for _ in ids) + ')', ids)
    return {row['violation_id']: row for row in result}


def list_cards(*, q: str = '', camera_id: str = '', from_t=None, to_t=None,
               limit: int = 20, after: str | None = None, scope: str = 'current') -> dict:
    """Unique reviewed plates. Bounded preview checks never inflate verified counts."""
    _pagination(limit, maximum=MAX_CARD_PAGE)
    if after is not None and (not isinstance(after, str) or not after.isascii()
                              or not after.isalnum() or len(after) > 16):
        raise CaseValidationError('Некорректный курсор страницы')
    clauses, params = _filters(q=q, camera_id=camera_id, from_t=from_t, to_t=to_t)
    clauses.insert(0, _scope(scope))
    where = ' AND '.join(clauses)
    total = db.query('SELECT COUNT(DISTINCT r.plate_key) total FROM violation_reviews r '
                     f'JOIN violations v ON v.id=r.violation_id WHERE {where}', params)[0]['total']
    page_clauses, page_params = list(clauses), list(params)
    if after:
        page_clauses.append('r.plate_key>?')
        page_params.append(after)
    groups = db.query('SELECT r.plate_key,MAX(r.plate) plate,COUNT(*) event_count,'
                     'COUNT(DISTINCT v.camera_id) camera_count,MIN(v.detected_t) first_detected_t,'
                     'MAX(v.fixed_t) last_fixed_t FROM violation_reviews r '
                     'JOIN violations v ON v.id=r.violation_id WHERE ' + ' AND '.join(page_clauses) +
                     ' GROUP BY r.plate_key ORDER BY r.plate_key LIMIT ?', [*page_params, limit + 1])
    has_more = len(groups) > limit
    groups = groups[:limit]
    # A large same-plate case remains visible and pageable; it never causes an
    # unbounded evidence scan or silently gets counted as fully checked.
    per_card = min(MAX_CARD_CHECKS, max(1, MAX_BOARD_CHECKS // max(1, len(groups))))
    items, attention = [], []
    for group in groups:
        rows = db.query('SELECT v.* FROM violations v JOIN violation_reviews r ON r.violation_id=v.id '
                        f'WHERE {where} AND r.plate_key=? ORDER BY v.fixed_t DESC,v.id DESC LIMIT ?',
                        [*params, group['plate_key'], per_card])
        saved = _review_rows(rows)
        events = [_safe_event(row, saved[row['id']]) for row in rows]
        verified = [event for event in events if event['review']['complete']]
        unavailable = len(events) - len(verified)
        unchecked = group['event_count'] - len(events)
        card = dict(group, verified_event_count=len(verified), unavailable_event_count=unavailable,
                    unchecked_event_count=unchecked, complete=(not unavailable and not unchecked),
                    events=verified[:PREVIEW_EVENTS], has_more_events=group['event_count'] > PREVIEW_EVENTS)
        (items if verified else attention).append(card)
    return {'items': items, 'attention': attention, 'total_groups': total, 'limit': limit,
            'next_after': groups[-1]['plate_key'] if has_more and groups else None,
            'scope': scope, 'integrity_check': 'source_and_filesystem_since_confirmation'}


def card_detail(plate_key: str, *, limit: int = 50, offset: int = 0, scope: str = 'current',
                q: str = '', camera_id: str = '', from_t=None, to_t=None) -> dict:
    _pagination(limit, offset)
    parsed = parse_plate(plate_key, allow_ocr_correction=False)
    if not parsed.is_exact:
        raise CaseNotFound('Карточка номера не найдена')
    key = parsed.normalized.replace(' ', '')
    clauses, params = _filters(q=q, camera_id=camera_id, from_t=from_t, to_t=to_t)
    clauses.extend([_scope(scope), 'r.plate_key=?'])
    params.append(key)
    where = ' AND '.join(clauses)
    total = db.query('SELECT COUNT(*) total FROM violation_reviews r '
                     f'JOIN violations v ON v.id=r.violation_id WHERE {where}', params)[0]['total']
    if not total:
        raise CaseNotFound('Карточка номера не найдена')
    rows = db.query('SELECT v.* FROM violations v JOIN violation_reviews r ON r.violation_id=v.id '
                    f'WHERE {where} ORDER BY v.fixed_t DESC,v.id DESC LIMIT ? OFFSET ?', [*params, limit, offset])
    saved = _review_rows(rows)
    events = [_safe_event(row, saved[row['id']], full=True) for row in rows]
    return {'plate_key': key, 'plate': parsed.normalized, 'events': events,
            'total_events': total, 'limit': limit, 'offset': offset,
            'next_offset': offset + len(events) if offset + len(events) < total else None,
            'scope': scope, 'integrity_check': 'strict_jpeg_and_hash'}


def list_review_queue(*, state: str = 'pending', camera_id: str = '', q: str = '',
                      limit: int = 50, offset: int = 0) -> dict:
    _pagination(limit, offset)
    if state not in ('pending', 'confirmed', 'rejected', 'resolved', 'all'):
        raise CaseValidationError('Неизвестное состояние проверки')
    if not isinstance(q, str) or len(q) > 100 or not isinstance(camera_id, str) or len(camera_id) > 64:
        raise CaseValidationError('Некорректный фильтр')
    clauses = ["(v.status IN ('fixed','review') OR r.violation_id IS NOT NULL)"]
    params = []
    if state == 'pending':
        clauses.append('r.violation_id IS NULL')
    elif state != 'all':
        clauses.append('r.state=?')
        params.append(state)
    if camera_id:
        clauses.append('v.camera_id=?')
        params.append(camera_id)
    if q:
        literal = q.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        compact = ''.join(q.upper().split()).replace('-', '')
        compact = compact.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        clauses.append("(v.plate LIKE ? ESCAPE '\\' OR r.plate LIKE ? ESCAPE '\\' "
                       "OR r.plate_key LIKE ? ESCAPE '\\' "
                       "OR REPLACE(REPLACE(UPPER(COALESCE(v.plate,'')),' ',''),'-','') LIKE ? ESCAPE '\\')")
        params.extend(['%' + literal + '%'] * 2 + ['%' + compact + '%'] * 2)
    where = ' AND '.join(clauses)
    join = 'FROM violations v LEFT JOIN violation_reviews r ON r.violation_id=v.id '
    total = db.query(f'SELECT COUNT(*) total {join} WHERE {where}', params)[0]['total']
    rows = db.query(f'SELECT v.* {join} WHERE {where} ORDER BY v.id DESC LIMIT ? OFFSET ?',
                    [*params, limit, offset])
    saved = _review_rows(rows)
    items = [_safe_event(row, saved.get(row['id'])) for row in rows]
    return {'items': items, 'total': total, 'limit': limit, 'offset': offset,
            'next_offset': offset + len(items) if offset + len(items) < total else None}


def review_history(violation_id: int, *, limit: int = 50, offset: int = 0) -> dict:
    _pagination(limit, offset)
    _source(violation_id)
    total = db.query('SELECT COUNT(*) total FROM violation_review_history WHERE violation_id=?', (violation_id,))[0]['total']
    rows = db.query('SELECT version,state,plate_key,plate,actor,note,created_t FROM violation_review_history '
                    'WHERE violation_id=? ORDER BY version DESC LIMIT ? OFFSET ?', (violation_id, limit, offset))
    return {'items': rows, 'total': total, 'limit': limit, 'offset': offset,
            'next_offset': offset + len(rows) if offset + len(rows) < total else None}


def rebind_after_restore(connection: sqlite3.Connection, path_map: dict[str, str], *,
                         frames_root: Path, stored_frames_root: str | None = None) -> dict:
    """Rebind unchanged reviewed evidence inside an explicit offline restore.

    The caller has already copied the backup to a NEW instance and rewritten
    evidence references. This helper never commits: path changes, current proof,
    immutable history and system audit belong to the caller's transaction. It
    accepts only source rows whose former fingerprint can be reconstructed
    unambiguously, and JPEG bytes matching the original HUMAN-reviewed hashes.
    Backup manifest hashes alone cannot establish that relationship.

    A different future runtime path (for example /app in Docker) cannot acquire
    this host's filesystem proof. Such reviews remain unchanged and are counted
    in needs_review, as are missing, edited or ambiguous materials. Existing
    human actors, decision times, notes and history are preserved.
    """
    counts = {'revalidated': 0, 'needs_review': 0}
    tables = {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND "
        "name IN ('violation_reviews','violation_review_history')")}
    if tables != {'violation_reviews', 'violation_review_history'}:
        return counts
    if not isinstance(path_map, dict) or any(
            not isinstance(old, str) or not old or not isinstance(new, str) or not new
            for old, new in path_map.items()):
        raise CaseValidationError('Некорректное сопоставление путей восстановления')
    root = Path(frames_root).resolve(strict=True)
    if not root.is_dir():
        raise CaseValidationError('Каталог восстановленных кадров не найден')
    runtime_root = PurePosixPath(stored_frames_root) if stored_frames_root is not None else None
    if runtime_root is not None and (not runtime_root.is_absolute() or '..' in runtime_root.parts
                                     or '\\' in str(runtime_root)):
        raise CaseValidationError('Некорректный каталог кадров целевой среды')
    reverse, ambiguous = {}, set()
    for old, new in path_map.items():
        if new in reverse and reverse[new] != old:
            ambiguous.add(new)
        reverse[new] = old

    # Do not mutate the caller's row_factory, including the restore CLI's
    # normal tuple factory. Each bounded cursor uses its own sqlite3.Row.
    cursor = connection.cursor()
    cursor.row_factory = sqlite3.Row
    if not connection.in_transaction:
        connection.execute('BEGIN IMMEDIATE')
    timestamp, last_id = time.time(), -1
    note = 'Пути кадров перенесены при восстановлении; исходные данные и сохранённые SHA-256 сверены'
    try:
        while True:
            batch = cursor.execute(
                "SELECT * FROM violation_reviews WHERE state IN ('confirmed','resolved') "
                'AND violation_id>? ORDER BY violation_id LIMIT 100', (last_id,)).fetchall()
            if not batch:
                break
            for saved_row in batch:
                saved = dict(saved_row)
                last_id = saved['violation_id']
                source_row = cursor.execute('SELECT * FROM violations WHERE id=?', (last_id,)).fetchone()
                try:
                    if source_row is None:
                        raise ValueError('Missing source event')
                    row = dict(source_row)
                    old_source = dict(row)
                    paths = {}
                    for field in ('shot_detect', 'shot_fix'):
                        ref = row.get(field)
                        if not ref or ref in ambiguous or ref not in reverse:
                            raise ValueError('Missing or ambiguous original reference')
                        old_source[field] = reverse[ref]
                        if runtime_root is None:
                            physical = Path(ref)
                            if not physical.is_absolute():
                                raise ValueError('Restored native path must be absolute')
                        else:
                            runtime_path = PurePosixPath(ref)
                            relative = runtime_path.relative_to(runtime_root)
                            if '..' in relative.parts or '\\' in ref or ':' in ref:
                                raise ValueError('Unsafe restored runtime path')
                            physical = root / str(relative)
                        paths[field] = _inside_evidence(str(physical), allowed_root=root)
                    if _source_fingerprint(old_source) != saved['source_fingerprint']:
                        raise ValueError('Source changed before or during backup')
                    _source_requirements(row)
                    if paths['shot_detect'] == paths['shot_fix']:
                        raise ValueError('Two evidence stages refer to the same file')
                    proofs = {}
                    for field, key in (('shot_detect', 'detected'), ('shot_fix', 'fixed')):
                        digest, signature = _proof(str(paths[field]), allowed_root=root)
                        if digest != saved[key + '_sha256']:
                            raise ValueError('Restored bytes differ from human-reviewed bytes')
                        # Filesystem signatures from this host cannot certify a
                        # future differently mounted runtime. Keep its old proof.
                        if not Path(row[field]).is_absolute() or Path(row[field]).resolve() != paths[field]:
                            raise ValueError('Filesystem proof belongs to another runtime')
                        proofs[key] = signature
                except (OSError, ValueError, RuntimeError, TypeError, SyntaxError, Warning, KeyError):
                    counts['needs_review'] += 1
                    continue

                data = dict(saved, version=saved['version'] + 1, updated_t=timestamp,
                            source_fingerprint=_source_fingerprint(row), evidence_proof=_json(proofs))
                connection.execute('UPDATE violation_reviews SET version=?,updated_t=?,'
                                   'source_fingerprint=?,evidence_proof=? WHERE violation_id=? AND version=?',
                                   (data['version'], timestamp, data['source_fingerprint'], data['evidence_proof'],
                                    last_id, saved['version']))
                details = dict(data, system_action='evidence_relocated', previous_version=saved['version'],
                               previous_source_fingerprint=saved['source_fingerprint'])
                connection.execute('INSERT INTO violation_review_history'
                                   '(violation_id,version,state,plate_key,plate,actor,note,created_t,details) '
                                   'VALUES(?,?,?,?,?,?,?,?,?)',
                                   (last_id, data['version'], data['state'], data['plate_key'], data['plate'],
                                    'system:restore', note, timestamp, _json(details)))
                connection.execute('INSERT INTO audit_log(actor,action,source_table,source_id,note,created_t) '
                                   'VALUES(?,?,?,?,?,?)',
                                   ('system:restore', 'case_evidence_relocated', 'violations', last_id, note, timestamp))
                counts['revalidated'] += 1
    finally:
        cursor.close()
    return counts
