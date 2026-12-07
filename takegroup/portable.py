"""Portable station handling: local takes, transfer and selection."""

import json
from dataclasses import dataclass
from sqlite3 import Connection

from score.parts import validate_label
from takegroup import TakeGroupConflict
from takegroup.ledger import check_ledger, record_success
from takegroup.takes import parse_takes, take_index


@dataclass(frozen=True)
class PortableGroup:
    session_id: str
    group_id: str
    source: str
    first_frame: int
    last_frame: int
    takes: list[dict]
    state: str
    decision: dict | None
    decision_request_id: str | None


def _from_row(row) -> PortableGroup:
    return PortableGroup(
        row['session_id'], row['group_id'], row['source'], row['first_frame'],
        row['last_frame'], json.loads(row['takes']), row['state'],
        json.loads(row['decision']) if row['decision'] is not None else None,
        row['decision_request_id'],
    )


def get_group(connection: Connection, session_id: object, group_id: object) -> PortableGroup | None:
    session_id = validate_label(session_id, 'session_id')
    group_id = validate_label(group_id, 'group_id')
    row = connection.execute(
        'SELECT * FROM portable_groups WHERE session_id = ? AND group_id = ?',
        (session_id, group_id),
    ).fetchone()
    return None if row is None else _from_row(row)


def require_group(connection: Connection, session_id: str, group_id: str) -> PortableGroup:
    group = get_group(connection, session_id, group_id)
    if group is None:
        raise KeyError(f'take group not found: {group_id}')
    return group


def ensure_session(connection: Connection, session_id: object) -> str:
    session_id = validate_label(session_id, 'session_id')
    connection.execute(
        'INSERT OR IGNORE INTO portable_sessions (session_id) VALUES (?)', (session_id,),
    )
    return session_id


def _proof(group: PortableGroup, kind: str, request_id: str, take_id: str | None = None) -> dict:
    proof = {
        'session_id': group.session_id,
        'group_id': group.group_id,
        'source': group.source,
        'first_frame': group.first_frame,
        'last_frame': group.last_frame,
        'takes': group.takes,
        'kind': kind,
        'role': 'portable',
        'request_id': request_id,
    }
    if take_id is not None:
        proof['take_id'] = take_id
    return proof


def load_takes(connection: Connection, session_id, group_id, request_id,
               source, first_frame, takes) -> dict:
    session_id = ensure_session(connection, session_id)
    group_id = validate_label(group_id, 'group_id')
    source = validate_label(source, 'source')
    if type(first_frame) is not int:
        raise ValueError('first_frame must be an integer')
    manifest = parse_takes(takes)
    params = {'group_id': group_id, 'source': source, 'first_frame': first_frame, 'takes': manifest}
    existing = check_ledger(connection, 'portable_requests', session_id,
                            request_id, 'load', params)
    if existing is not None:
        return existing
    row = connection.execute(
        'SELECT takes, source, first_frame, last_frame FROM portable_groups '
        'WHERE session_id = ? AND group_id = ?',
        (session_id, group_id),
    ).fetchone()
    if row is not None:
        loaded = {
            'takes': json.loads(row['takes']), 'source': row['source'],
            'first_frame': row['first_frame'], 'last_frame': row['last_frame'],
        }
        if loaded != {'takes': manifest, 'source': source, 'first_frame': first_frame,
                      'last_frame': first_frame + 1}:
            raise TakeGroupConflict('the loaded take manifest is fixed')
        response = {'status': 'loaded', 'session_id': session_id,
                    'group_id': group_id, 'takes': manifest}
    else:
        connection.execute(
            '''INSERT INTO portable_groups
               (session_id, group_id, source, first_frame, last_frame, takes, state)
               VALUES (?, ?, ?, ?, ?, ?, 'loaded')''',
            (session_id, group_id, source, first_frame, first_frame + 1,
             json.dumps(manifest)),
        )
        response = {'status': 'loaded', 'session_id': session_id,
                    'group_id': group_id, 'takes': manifest}
    record_success(connection, 'portable_requests', session_id, request_id,
                   'load', params, response)
    return response


def transfer(connection: Connection, session_id, group_id, request_id) -> dict:
    session_id = ensure_session(connection, session_id)
    group = require_group(connection, session_id, validate_label(group_id, 'group_id'))
    params = {'group_id': group.group_id}
    existing = check_ledger(connection, 'portable_requests', session_id,
                            request_id, 'transfer', params)
    if existing is not None:
        return existing
    if group.state != 'loaded':
        raise TakeGroupConflict('the portable station has already settled this group')
    proof = _proof(group, 'transferred', request_id)
    connection.execute(
        "UPDATE portable_groups SET state = 'transferred', decision = ?, "
        "decision_request_id = ? WHERE session_id = ? AND group_id = ?",
        (json.dumps({'kind': 'transferred'}), request_id, group.session_id, group.group_id),
    )
    response = {'status': 'transferred', 'session_id': group.session_id,
                'group_id': group.group_id, 'proof': proof}
    record_success(connection, 'portable_requests', session_id, request_id,
                   'transfer', params, response)
    return response


def select(connection: Connection, session_id, group_id, request_id, take_id) -> dict:
    session_id = ensure_session(connection, session_id)
    group = require_group(connection, session_id, validate_label(group_id, 'group_id'))
    take_id = validate_label(take_id, 'take_id')
    if take_id not in take_index(group.takes):
        raise TakeGroupConflict(f'unknown take_id for this group: {take_id}')
    params = {'group_id': group.group_id, 'take_id': take_id}
    existing = check_ledger(connection, 'portable_requests', session_id,
                            request_id, 'select', params)
    if existing is not None:
        return existing
    if group.state != 'loaded':
        raise TakeGroupConflict('the portable station has already settled this group')
    decision = {'kind': 'selected', 'take_id': take_id}
    proof = _proof(group, 'selected', request_id, take_id)
    connection.execute(
        "UPDATE portable_groups SET state = 'selected', decision = ?, decision_request_id = ? "
        'WHERE session_id = ? AND group_id = ?',
        (json.dumps(decision), request_id, group.session_id, group.group_id),
    )
    response = {'status': 'selected', 'session_id': group.session_id,
                'group_id': group.group_id, 'proof': proof}
    record_success(connection, 'portable_requests', session_id, request_id,
                   'select', params, response)
    return response


def inspect(connection: Connection, session_id, group_id) -> dict:
    session_id = validate_label(session_id, 'session_id')
    row = connection.execute(
        'SELECT 1 FROM portable_sessions WHERE session_id = ?', (session_id,),
    ).fetchone()
    if row is None:
        raise KeyError('session not found')
    group = require_group(connection, session_id, validate_label(group_id, 'group_id'))
    return {
        'status': 'inspected',
        'session_id': group.session_id,
        'group_id': group.group_id,
        'decision': group.decision,
    }
