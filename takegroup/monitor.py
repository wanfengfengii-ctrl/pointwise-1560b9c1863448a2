"""Monitor station handling of registered two-frame take groups."""

import json
from dataclasses import dataclass
from sqlite3 import Connection

from rehearsal.seating import get_seat
from rehearsal.session import read_session
from score.parts import validate_label
from source.frames import read_source_frame
from takegroup import TakeGroupConflict
from takegroup.ledger import check_ledger, record_success
from takegroup.takes import parse_takes, take_index


@dataclass(frozen=True)
class TakeGroup:
    session_id: str
    group_id: str
    source: str
    first_frame: int
    last_frame: int
    policy: str
    takes: list[dict]
    state: str
    decision: dict | None
    decision_role: str | None
    decision_request_id: str | None
    compatible: tuple[str, ...] | None


def _from_row(row) -> TakeGroup:
    return TakeGroup(
        row['session_id'], row['group_id'], row['source'], row['first_frame'],
        row['last_frame'], row['policy'], json.loads(row['takes']), row['state'],
        json.loads(row['decision']) if row['decision'] is not None else None,
        row['decision_role'], row['decision_request_id'],
        tuple(json.loads(row['compatible_take_ids'])) if row['compatible_take_ids'] is not None else None,
    )


def get_group(connection: Connection, session_id: object, group_id: object) -> TakeGroup | None:
    session_id = validate_label(session_id, 'session_id')
    group_id = validate_label(group_id, 'group_id')
    row = connection.execute(
        'SELECT * FROM take_groups WHERE session_id = ? AND group_id = ?',
        (session_id, group_id),
    ).fetchone()
    return None if row is None else _from_row(row)


def require_group(connection: Connection, session_id: str, group_id: str) -> TakeGroup:
    group = get_group(connection, session_id, group_id)
    if group is None:
        raise KeyError(f'take group not found: {group_id}')
    return group


def find_session_group(connection: Connection, session_id: str, source: str,
                       frame: int) -> TakeGroup | None:
    rows = connection.execute(
        'SELECT * FROM take_groups WHERE session_id = ?', (session_id,),
    ).fetchall()
    for row in rows:
        group = _from_row(row)
        if group.source == source and group.first_frame <= frame <= group.last_frame:
            return group
    return None


def list_session_groups(connection: Connection, session_id: str) -> list[TakeGroup]:
    rows = connection.execute(
        'SELECT * FROM take_groups WHERE session_id = ? ORDER BY group_id', (session_id,),
    ).fetchall()
    return [_from_row(row) for row in rows]


def register(connection: Connection, session_id, group_id, request_id, source,
             first_frame, policy='first_listen') -> dict:
    session = read_session(connection, session_id)
    if session is None:
        raise KeyError('session not found')
    if session.phase != 'active':
        raise TakeGroupConflict('registration requires an active rehearsal')
    group_id = validate_label(group_id, 'group_id')
    source = validate_label(source, 'source')
    get_seat(connection, session.session_id, source)
    if type(first_frame) is not int:
        raise ValueError('first_frame must be an integer')
    if policy not in ('first_listen', 'explicit'):
        raise ValueError('policy must be first_listen or explicit')
    if session.beats is None or not session.beats.contains(first_frame) \
            or not session.beats.contains(first_frame + 1):
        raise TakeGroupConflict('the two registered frames must lie inside the score')
    for frame in (first_frame, first_frame + 1):
        if read_source_frame(connection, session.session_id, source, frame) is not None:
            raise TakeGroupConflict('a protected frame was already formally sent')
    params = {
        'group_id': group_id, 'source': source,
        'first_frame': first_frame, 'policy': policy,
    }
    existing = check_ledger(connection, 'take_requests', session.session_id,
                            request_id, 'register', params)
    if existing is not None:
        return existing
    if list_session_groups(connection, session.session_id):
        raise TakeGroupConflict('this session already has a take group')
    connection.execute(
        '''INSERT INTO take_groups
           (session_id, group_id, source, first_frame, last_frame, policy, takes, state)
           VALUES (?, ?, ?, ?, ?, ?, '[]', 'loaded')''',
        (session.session_id, group_id, source, first_frame, first_frame + 1, policy),
    )
    response = {'status': 'registered', 'session_id': session.session_id,
                'group_id': group_id, 'source': source,
                'first_frame': first_frame, 'last_frame': first_frame + 1, 'policy': policy}
    record_success(connection, 'take_requests', session.session_id, request_id,
                   'register', params, response)
    return response


def load_takes(connection: Connection, session_id, group_id, request_id,
               source, first_frame, takes) -> dict:
    session = read_session(connection, session_id)
    if session is None:
        raise KeyError('session not found')
    group = require_group(connection, session.session_id, validate_label(group_id, 'group_id'))
    source = validate_label(source, 'source')
    if type(first_frame) is not int:
        raise ValueError('first_frame must be an integer')
    manifest = parse_takes(takes)
    if (source, first_frame) != (group.source, group.first_frame):
        raise TakeGroupConflict('the load does not match the registered source and first frame')
    params = {'group_id': group.group_id, 'source': source,
              'first_frame': first_frame, 'takes': manifest}
    existing = check_ledger(connection, 'take_requests', session.session_id,
                            request_id, 'load', params)
    if existing is not None:
        return existing
    if group.takes:
        if group.takes != manifest:
            raise TakeGroupConflict('the loaded take manifest is fixed')
    else:
        connection.execute(
            'UPDATE take_groups SET takes = ? WHERE session_id = ? AND group_id = ?',
            (json.dumps(manifest), group.session_id, group.group_id),
        )
    response = {'status': 'loaded', 'session_id': group.session_id,
                'group_id': group.group_id, 'takes': manifest}
    record_success(connection, 'take_requests', session.session_id, request_id,
                   'load', params, response)
    return response


def _verify_proof(proof: object, group: TakeGroup) -> dict:
    if not isinstance(proof, dict):
        raise ValueError('proof must be a JSON object')
    keys = {'session_id', 'group_id', 'source', 'first_frame', 'last_frame',
            'takes', 'kind', 'role', 'request_id'}
    if proof.get('kind') == 'selected':
        keys |= {'take_id'}
    if proof.keys() != keys:
        raise ValueError('proof does not have the portable decision shape')
    if proof['role'] != 'portable' or not isinstance(proof['request_id'], str) \
            or not proof['request_id'].strip():
        raise ValueError('proof must originate from a portable decision')
    if proof['session_id'] != group.session_id or proof['group_id'] != group.group_id:
        raise TakeGroupConflict('the proof belongs to a different group')
    if (proof['source'], proof['first_frame'], proof['last_frame']) \
            != (group.source, group.first_frame, group.last_frame):
        raise TakeGroupConflict('the proof span does not match the registration')
    if proof['takes'] != group.takes:
        raise TakeGroupConflict('the proof manifest does not match the loaded takes')
    if not group.takes:
        raise TakeGroupConflict('the local take manifest is not loaded yet')
    if proof['kind'] == 'transferred':
        return {'kind': 'transferred'}
    if proof['kind'] == 'selected':
        if proof['take_id'] not in take_index(group.takes):
            raise TakeGroupConflict('the proof names an unknown take')
        return {'kind': 'selected', 'take_id': proof['take_id']}
    raise ValueError('unknown proof kind')


def accept(connection: Connection, session_id, group_id, request_id, proof) -> dict:
    session = read_session(connection, session_id)
    if session is None:
        raise KeyError('session not found')
    group = require_group(connection, session.session_id, validate_label(group_id, 'group_id'))
    params = {'group_id': group.group_id, 'proof': proof}
    existing = check_ledger(connection, 'take_requests', session.session_id,
                            request_id, 'accept', params)
    if existing is not None:
        return existing
    decision = _verify_proof(proof, group)
    if group.state != 'loaded':
        raise TakeGroupConflict('this group has already been settled')
    if decision['kind'] == 'transferred':
        new_state = 'transferred'
    else:
        new_state = 'selected'
    connection.execute(
        'UPDATE take_groups SET state = ?, decision = ?, decision_role = ?, '
        'decision_request_id = ? WHERE session_id = ? AND group_id = ?',
        (new_state, json.dumps(decision), proof['role'], proof['request_id'],
         group.session_id, group.group_id),
    )
    response = {'status': 'accepted', 'session_id': group.session_id,
                'group_id': group.group_id, 'decision': decision}
    record_success(connection, 'take_requests', session.session_id, request_id,
                   'accept', params, response)
    return response


def select(connection: Connection, session_id, group_id, request_id, take_id) -> dict:
    session = read_session(connection, session_id)
    if session is None:
        raise KeyError('session not found')
    group = require_group(connection, session.session_id, validate_label(group_id, 'group_id'))
    take_id = validate_label(take_id, 'take_id')
    params = {'group_id': group.group_id, 'take_id': take_id}
    existing = check_ledger(connection, 'take_requests', session.session_id,
                            request_id, 'select', params)
    if existing is not None:
        return existing
    if group.state != 'transferred':
        raise TakeGroupConflict('the monitor can select only after holding the transfer proof')
    if take_id not in take_index(group.takes):
        raise TakeGroupConflict(f'unknown take_id for this group: {take_id}')
    if group.compatible is not None and take_id not in group.compatible:
        raise TakeGroupConflict('the take cannot satisfy the protected hearings already issued')
    decision = {'kind': 'selected', 'take_id': take_id}
    connection.execute(
        "UPDATE take_groups SET state = 'selected', decision = ?, decision_role = 'monitor', "
        'decision_request_id = ? WHERE session_id = ? AND group_id = ?',
        (json.dumps(decision), request_id, group.session_id, group.group_id),
    )
    response = {'status': 'selected', 'session_id': group.session_id,
                'group_id': group.group_id, 'decision': decision}
    record_success(connection, 'take_requests', session.session_id, request_id,
                   'select', params, response)
    return response


def _available_take_ids(group: TakeGroup) -> list[str]:
    if group.state == 'selected':
        return [group.decision['take_id']]
    if group.state == 'transferred':
        pool = group.compatible if group.compatible is not None \
            else tuple(take_index(group.takes))
        return [take_id for take_id in take_index(group.takes) if take_id in pool]
    return []


def inspect(connection: Connection, session_id, group_id) -> dict:
    session = read_session(connection, session_id)
    if session is None:
        raise KeyError('session not found')
    group = require_group(connection, session.session_id, validate_label(group_id, 'group_id'))
    rows = connection.execute(
        'SELECT receipt_id FROM group_deliveries WHERE session_id = ? AND group_id = ? '
        'ORDER BY receipt_id',
        (group.session_id, group.group_id),
    ).fetchall()
    return {
        'status': 'inspected',
        'session_id': group.session_id,
        'group_id': group.group_id,
        'policy': group.policy,
        'decision': group.decision,
        'available_take_ids': _available_take_ids(group),
        'receipt_ids': [row['receipt_id'] for row in rows],
    }


def undecided_group(connection: Connection, session_id: str) -> TakeGroup | None:
    for group in list_session_groups(connection, session_id):
        if group.state != 'selected':
            return group
    return None


def selected_group(connection: Connection, session_id: str) -> TakeGroup | None:
    for group in list_session_groups(connection, session_id):
        if group.state == 'selected':
            return group
    return None
