import json
from dataclasses import dataclass
from sqlite3 import Connection

from monitor.receipts import list_session_receipts
from review.by_seat import group_by_listening_seat, select_report_seat
from review.coverage import summarize_coverage
from review.origins import resolve_receipt_origin
from score.beats import BeatRange
from takegroup import monitor as monitor_store


@dataclass(frozen=True)
class Closeout:
    closeout_id: int
    session_id: str
    beats: BeatRange
    members: dict[str, list[dict]]


def freeze_closeout(connection: Connection, session_id: str, beats: BeatRange,
                    seats: dict[str, str]) -> int:
    receipts = list_session_receipts(connection, session_id)
    groups = group_by_listening_seat(seats, receipts)
    members = {
        seat: [{'frame': receipt.frame, 'receipt_id': receipt.receipt_id} for receipt in group]
        for seat, group in groups.items()
    }
    cursor = connection.execute(
        'INSERT INTO closeouts (session_id, first_frame, last_frame, members) VALUES (?, ?, ?, ?)',
        (session_id, str(beats.first), str(beats.last), json.dumps(members)),
    )
    return cursor.lastrowid


def read_closeout(connection: Connection, closeout_id: object) -> Closeout:
    if type(closeout_id) is not int or closeout_id < 1:
        raise ValueError('closeout_id must be a positive integer')
    row = connection.execute(
        'SELECT * FROM closeouts WHERE closeout_id = ?', (str(closeout_id),),
    ).fetchone()
    if row is None:
        raise KeyError('closeout not found')
    beats = BeatRange(int(row['first_frame']), int(row['last_frame']))
    return Closeout(row['closeout_id'], row['session_id'], beats, json.loads(row['members']))


def _take_group_section(connection: Connection, session_id: str) -> dict | None:
    group = monitor_store.selected_group(connection, session_id)
    if group is None:
        return None
    selected_take_id = group.decision['take_id']
    selected_frames = next(
        item['frames'] for item in group.takes if item['take_id'] == selected_take_id
    )
    return {
        'group_id': group.group_id,
        'selected_take_id': selected_take_id,
        'selected_frames': selected_frames,
        'decision_origin': {
            'role': group.decision_role,
            'request_id': group.decision_request_id,
        },
    }


def report_closeout(connection: Connection, closeout_id, seat=None) -> dict:
    from takegroup.delivery import augment_receipt, is_group_receipt

    snapshot = read_closeout(connection, closeout_id)
    selected = select_report_seat(snapshot.members, seat)
    seats = {}
    for listener, refs in selected.items():
        deliveries = []
        for ref in refs:
            if is_group_receipt(connection, ref['receipt_id']):
                deliveries.append(augment_receipt(connection, ref['receipt_id']))
            else:
                deliveries.append(
                    resolve_receipt_origin(
                        connection, snapshot.session_id, listener, ref['frame'], ref['receipt_id'],
                    )
                )
        coverage = summarize_coverage(snapshot.beats, (delivery['frame'] for delivery in deliveries))
        seats[listener] = {'deliveries': deliveries, 'coverage': coverage.as_json()}
    result = {
        'status': 'report',
        'closeout_id': snapshot.closeout_id,
        'session_id': snapshot.session_id,
        **snapshot.beats.as_json(),
        'seats': seats,
    }
    take_group = _take_group_section(connection, snapshot.session_id)
    if take_group is not None:
        result['take_group'] = take_group
    return result
