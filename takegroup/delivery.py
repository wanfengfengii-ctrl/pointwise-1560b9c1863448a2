"""Protected /listen handling for registered two-frame take groups."""

import json
from sqlite3 import Connection

from monitor.mix import MAX_SAMPLE, MIN_SAMPLE, mix_samples
from monitor.readiness import assess_readiness
from monitor.receipts import append_receipt, find_receipt
from rehearsal.listen_plan import get_frozen_sources
from rehearsal.seating import get_seat
from rehearsal.session import read_session
from score.parts import validate_label
from takegroup import TakeGroupConflict
from takegroup import monitor as monitor_store
from takegroup.takes import take_index


PENDING_REASON = 'pending_take_group'


def protected_group(connection: Connection, session_id: str, sources: tuple[str, ...],
                    frame: int):
    for source in sources:
        group = monitor_store.find_session_group(connection, session_id, source, frame)
        if group is not None:
            return group
    return None


def find_group_delivery(connection: Connection, session_id: str, seat: str,
                        request_id: str):
    row = connection.execute(
        'SELECT * FROM group_deliveries WHERE session_id = ? AND seat = ? AND request_id = ?',
        (session_id, seat, request_id),
    ).fetchone()
    return row


def _pending(group, *, frame=None, missing=None) -> dict:
    result = {'status': 'waiting', 'reason': PENDING_REASON, 'group_id': group.group_id}
    if frame is not None:
        result['frame'] = frame
    if missing:
        result['missing'] = list(missing)
    return result


def _compatible_takes(group, requested_value: int, other_value: int, offset: int) -> list[str]:
    matches = []
    for take_id, frames in take_index(group.takes).items():
        frame = frames[offset]
        if frame['kind'] == 'silence':
            produced = other_value
        else:
            produced = mix_samples([other_value, frame['value']])
        if produced == requested_value:
            matches.append(take_id)
    return matches


def _apply_decision(connection, group, decision, role, request_id) -> None:
    state = 'selected' if decision['kind'] == 'selected' else 'transferred'
    connection.execute(
        'UPDATE take_groups SET state = ?, decision = ?, decision_role = ?, '
        'decision_request_id = ? WHERE session_id = ? AND group_id = ?',
        (state, json.dumps(decision), role, request_id, group.session_id, group.group_id),
    )


def _narrow_compatible(connection, group, compatible: list[str]) -> None:
    connection.execute(
        'UPDATE take_groups SET compatible_take_ids = ? WHERE session_id = ? AND group_id = ?',
        (json.dumps(compatible), group.session_id, group.group_id),
    )


def deliver_protected(connection: Connection, session_id, seat, frame, value, request_id) -> dict:
    session = read_session(connection, session_id)
    if session is None:
        raise KeyError('session not found')
    get_seat(connection, session.session_id, seat)
    if type(frame) is not int:
        raise ValueError('frame must be an integer')
    if type(value) is not int or not MIN_SAMPLE <= value <= MAX_SAMPLE:
        raise ValueError('value must be an integer within the clamped sample range')
    request_id = validate_label(request_id, 'request_id')

    members = get_frozen_sources(connection, session, seat)
    group = protected_group(connection, session.session_id, members, frame)
    if group is None:
        raise TakeGroupConflict('the request does not address a registered take group')

    replayed = find_group_delivery(connection, session.session_id, seat, request_id)
    if replayed is not None:
        original = find_receipt(connection, session.session_id, seat, frame)
        if replayed['frame'] != frame or original is None or original.value != value:
            raise TakeGroupConflict('request_id was already used with different parameters')
        return augment_receipt(connection, replayed['receipt_id'])

    # Other sources still follow the ordinary readiness rules.
    other_sources = tuple(source for source in members if source != group.source)
    readiness = assess_readiness(connection, session.session_id, frame, other_sources)
    if readiness.missing:
        return _pending(group, frame=frame, missing=readiness.missing)
    other_origins = [item.as_origin() for item in readiness.evidence]
    other_value = mix_samples(
        origin['value'] for origin in other_origins if origin['kind'] == 'sample'
    )

    if group.state == 'loaded' and not group.takes:
        return _pending(group, frame=frame)

    offset = frame - group.first_frame
    compatible = _compatible_takes(group, value, other_value, offset)
    if group.state == 'selected':
        chosen = group.decision['take_id']
        if chosen not in compatible:
            raise TakeGroupConflict('no selected take can satisfy this protected hearing')
        basis_take_ids = [chosen]
    else:
        if not compatible:
            raise TakeGroupConflict('no take can satisfy this protected hearing')
        if group.compatible is not None:
            compatible = [take_id for take_id in compatible if take_id in group.compatible]
            if not compatible:
                raise TakeGroupConflict('no take can satisfy the whole protected hearing chain')
        basis_take_ids = compatible
        if group.state == 'loaded':
            # No accepted portable proof yet: nothing can be issued.
            return _pending(group, frame=frame)
        if group.policy == 'first_listen':
            chosen = sorted(compatible)[0]
            decision = {'kind': 'selected', 'take_id': chosen}
            _apply_decision(connection, group, decision, 'monitor', request_id)
            group = monitor_store.require_group(connection, group.session_id, group.group_id)
            basis_take_ids = [chosen]
        else:
            _narrow_compatible(connection, group, compatible)

    if group.state == 'selected':
        chosen = group.decision['take_id']
        take_frame = take_index(group.takes)[chosen][offset]
        sources = [*other_origins, {'source': group.source, **take_frame}]
    else:
        sources = other_origins

    receipt = append_receipt(connection, session.session_id, seat, frame, value, sources)
    connection.execute(
        '''INSERT INTO group_deliveries
           (receipt_id, session_id, group_id, seat, frame, request_id, take_ids)
           VALUES (?, ?, ?, ?, ?, ?, ?)''',
        (receipt.receipt_id, session.session_id, group.group_id, seat, frame,
         request_id, json.dumps(basis_take_ids)),
    )
    return augment_receipt(connection, receipt.receipt_id)


def augment_receipt(connection: Connection, receipt_id: int) -> dict:
    row = connection.execute(
        'SELECT * FROM group_deliveries WHERE receipt_id = ?', (receipt_id,),
    ).fetchone()
    receipt = find_receipt(connection, row['session_id'], row['seat'], row['frame'])
    if receipt is None or receipt.receipt_id != receipt_id:
        raise RuntimeError('protected receipt lost its delivery record')
    result = receipt.as_result()
    result['take_basis'] = {
        'group_id': row['group_id'],
        'take_ids': json.loads(row['take_ids']),
    }
    return result


def is_group_receipt(connection: Connection, receipt_id: int) -> bool:
    row = connection.execute(
        'SELECT 1 FROM group_deliveries WHERE receipt_id = ?', (receipt_id,),
    ).fetchone()
    return row is not None
