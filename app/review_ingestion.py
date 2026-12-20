"""Bounded payload validation and short, transaction-owned metadata ingestion."""

import errno
import json
import math
import sqlite3
from contextlib import contextmanager, suppress
from enum import StrEnum, auto

from app import review_repository as repository
from app.db import connect_db
from app.frigate_identifiers import valid_identifier
from app.terminal_evidence import evidence_hint, ready, remember_hint, terminal_complete

MAX_PAYLOAD_BYTES = 1024 * 1024
MAX_MEMBERS = 4096


class ReviewInputError(ValueError):
    """A malformed payload, with no remote text in its diagnostic."""


class _WriteStage(StrEnum):
    CONNECT = auto()
    CONNECTION_SETUP = auto()
    BEGIN = auto()
    SQL = auto()
    COMMIT = auto()
    ROLLBACK = auto()
    CLOSE_BEFORE_COMMIT = auto()
    CLOSE_AFTER_COMMIT = auto()


def write_failure_details(error):
    """Describe a callback failure without including exception messages or arguments."""
    context = getattr(error, '_review_write_context', None)
    stage, identity = context if type(context) is tuple and len(context) == 2 else (None, None)
    exception = type(error).__name__
    if not (len(exception) <= 80 and exception.isascii() and exception.isidentifier()):
        exception = 'unknown'
    details = [f'exception={exception}',
               f'stage={stage if type(stage) is _WriteStage else "unknown"}']
    if type(identity) is str and valid_identifier(identity):
        details.append(f'id={identity}')
    if isinstance(error, sqlite3.Error):
        code = getattr(error, 'sqlite_errorcode', None)
        name = getattr(error, 'sqlite_errorname', None)
        if type(code) is int and 0 <= code <= 0x7fffffff:
            details.append(f'sqlite_errorcode={code}')
            if (type(name) is str and len(name) <= 64 and name.startswith('SQLITE_')
                    and name.isascii() and name.isidentifier()
                    and getattr(sqlite3, name, None) == code):
                details.append(f'sqlite_errorname={name}')
            if (code & 0xff) == sqlite3.SQLITE_BUSY:
                details.append('detail=database_busy')
            elif (code & 0xff) == sqlite3.SQLITE_LOCKED:
                details.append('detail=database_locked')
    elif isinstance(error, OSError):
        number = error.errno
        if type(number) is int and number in errno.errorcode:
            details.append(f'errno={number} ({errno.errorcode[number]})')
    return ' '.join(details)


def identifier(value, *, allow_dot_segments=True):
    if not valid_identifier(value, allow_dot_segments=allow_dot_segments):
        raise ReviewInputError('invalid_identifier')
    return value


def timestamp(value):
    try:
        if type(value) in (int, float) and math.isfinite(value) and value >= 0:
            return value
    except OverflowError:
        pass
    raise ReviewInputError('invalid_timestamp')


def decode_payload(payload):
    if not isinstance(payload, (bytes, str)) or len(payload) > MAX_PAYLOAD_BYTES:
        raise ReviewInputError('invalid_payload')
    try:
        value = json.loads(payload)
    except (ValueError, UnicodeError, RecursionError):
        raise ReviewInputError('invalid_payload') from None
    if not isinstance(value, dict) or value.get('type') not in ('new', 'update', 'end'):
        raise ReviewInputError('invalid_lifecycle')
    if not isinstance(value.get('after'), dict):
        raise ReviewInputError('invalid_payload')
    return value


def normalize_review(value, *, ended=False):
    if not isinstance(value, dict) or not isinstance(value.get('data'), dict):
        raise ReviewInputError('invalid_review')
    start = timestamp(value.get('start_time'))
    end = value.get('end_time')
    if end is not None:
        end = timestamp(end)
        if end < start:
            raise ReviewInputError('invalid_interval')
    if ended and end is None:
        raise ReviewInputError('missing_end')
    severity = value.get('severity')
    if severity is not None and severity not in ('alert', 'detection'):
        raise ReviewInputError('invalid_severity')
    data = value['data']
    members = data.get('detections')
    if not isinstance(members, list) or len(members) > MAX_MEMBERS:
        raise ReviewInputError('invalid_membership')
    members = tuple(dict.fromkeys(identifier(item, allow_dot_segments=False) for item in members))
    # Context is deliberately not persisted or used as independent evidence.
    for field in ('objects', 'verified_objects', 'sub_labels', 'zones'):
        items = data.get(field, [])
        if not isinstance(items, list) or len(items) > MAX_MEMBERS:
            raise ReviewInputError('invalid_context')
        for item in items:
            if not isinstance(item, str) or len(item) > 256 or not item.isprintable():
                raise ReviewInputError('invalid_context')
    return {'review_id': identifier(value.get('id'), allow_dot_segments=False), 'camera_name': identifier(value.get('camera')),
            'start_time': start, 'end_time': end, 'severity': severity, 'members': members}


def normalize_event(value, *, ended=False):
    if not isinstance(value, dict):
        raise ReviewInputError('invalid_event')
    start = timestamp(value.get('start_time'))
    end = value.get('end_time')
    if end is not None:
        end = timestamp(end)
        if end < start:
            raise ReviewInputError('invalid_interval')
    if ended and end is None:
        raise ReviewInputError('missing_end')
    return {'event_id': identifier(value.get('id'), allow_dot_segments=False), 'camera_name': identifier(value.get('camera')),
            'label': identifier(value.get('label')), 'start_time': start, 'end_time': end}


@contextmanager
def metadata_connection(path, *, callback=False, diagnostic_id=None):
    stage = _WriteStage.CONNECT
    committed = False
    try:
        conn = connect_db(path, row_factory=False)
        try:
            stage = _WriteStage.CONNECTION_SETUP
            conn.execute(f'PRAGMA busy_timeout={50 if callback else 250}')
            stage = _WriteStage.BEGIN
            conn.execute('BEGIN IMMEDIATE')
            stage = _WriteStage.SQL
            yield conn
            stage = _WriteStage.COMMIT
            conn.commit()
            committed = True
        except BaseException:
            failed_stage = stage
            stage = _WriteStage.ROLLBACK
            conn.rollback()
            stage = failed_stage
            raise
        finally:
            # Successful cleanup leaves the earlier failure stage intact.
            previous_stage = stage
            stage = _WriteStage.CLOSE_AFTER_COMMIT if committed else _WriteStage.CLOSE_BEFORE_COMMIT
            conn.close()
            stage = previous_stage
    except (sqlite3.Error, OSError, RuntimeError) as error:
        if diagnostic_id is not None:
            with suppress(Exception):
                error._review_write_context = (stage, diagnostic_id)
        raise


def apply_review(conn, review, *, now, from_api=False):
    """Merge valid facts, preserving conflicting membership for diagnosis.

    Returns a fixed diagnostic code or None. Never finalizes observations.
    """
    values = {key: value for key, value in review.items() if key != 'members'}
    old = repository.get_review(conn, review['review_id'])
    if old and old['camera_name'] != review['camera_name']:
        _review_issue(conn, old['review_id'], 'camera_mismatch')
        return 'camera_mismatch'
    current = repository.upsert_review(conn, **values)
    changed = old != current
    conflict = False
    for event_id in review['members']:
        event = repository.get_event(conn, event_id)
        if event and (event['camera_name'] != review['camera_name']
                      or event['review_id'] not in (None, review['review_id'])):
            conflict = True
            # IDs are bounded validated identifiers, never rendered in normal health UI.
            conn.execute('UPDATE frigate_review_events SET last_error=? WHERE event_id=?',
                         (f'membership_conflict:{review["review_id"]}', event_id))
            if event['review_id']:
                _review_issue(conn, event['review_id'], 'membership_conflict')
            continue
        if current['state'] == 'finalized' and (not event or event['review_id'] is None):
            conflict = True
            continue
        changed |= event is None or event['review_id'] is None
        member = repository.upsert_event(conn, event_id, camera_name=review['camera_name'],
                                         review_id=review['review_id'])
        if ready(member) and not terminal_complete(member) and (event is None or not ready(event)):
            repository.set_event_retry(conn, event_id, retry_count=0)
    if conflict:
        _review_issue(conn, review['review_id'], 'membership_conflict')
        return 'membership_conflict'
    # An ordinary replay must not silently clear a previously diagnosed conflict.
    if current['last_error'] in ('membership_conflict', 'camera_mismatch'):
        return current['last_error']
    if from_api or changed:
        state = current['state']
        if state in ('deferred', 'incomplete'):
            state = 'closing' if current['end_time'] is not None else 'active'
        repository.set_review_state(
            conn, review['review_id'], state,
            reconciliation_status='synced' if from_api else 'pending',
            next_retry_at=(now + 60 if current['end_time'] is None else None) if from_api else now,
        )
    return None


def _review_issue(conn, review_id, code):
    conn.execute('''UPDATE frigate_reviews SET reconciliation_status='incomplete',
        last_error=?, next_retry_at=NULL, updated_at=datetime('now') WHERE review_id=?''',
                 (code, review_id))


def ingest_review(path, payload, cameras, *, now):
    envelope = decode_payload(payload)
    review = normalize_review(envelope['after'], ended=envelope['type'] == 'end')
    if review['camera_name'] not in cameras:
        return False, None
    with metadata_connection(path, callback=True, diagnostic_id=review['review_id']) as conn:
        issue = apply_review(conn, review, now=now)
    return True, issue


def ingest_event(path, payload, cameras):
    envelope = decode_payload(payload)
    event = normalize_event(envelope['after'], ended=envelope['type'] == 'end')
    if event['camera_name'] not in cameras or event['label'] != 'bird':
        return False
    with metadata_connection(path, callback=True, diagnostic_id=event['event_id']) as conn:
        old = repository.get_event(conn, event['event_id'])
        row = repository.upsert_event(conn, **event)
        remember_hint(conn, event['event_id'], evidence_hint(envelope['after'], ended=envelope['type'] == 'end'))
        if ready(row) and not terminal_complete(row) and (old is None or not ready(old)):
            repository.set_event_retry(conn, event['event_id'], retry_count=0)
    return True
