from sqlite3 import Connection

from monitor.mix import mix_samples
from monitor.readiness import assess_readiness
from monitor.receipts import append_receipt, find_receipt, last_delivered_frame
from rehearsal.listen_plan import get_frozen_sources
from rehearsal.seating import get_seat
from rehearsal.session import StageConflict, read_session
from takegroup import delivery as group_delivery


def listen_frame(connection: Connection, session_id, seat, frame, value=None, request_id=None) -> dict:
    session = read_session(connection, session_id)
    if session is None:
        raise KeyError('session not found')
    get_seat(connection, session.session_id, seat)
    if type(frame) is not int:
        raise ValueError('frame must be an integer')
    protected_request = value is not None or request_id is not None
    if protected_request and (value is None or request_id is None):
        raise ValueError('protected listens require both value and request_id')

    prior = find_receipt(connection, session.session_id, seat, frame)
    if prior is not None:
        if group_delivery.is_group_receipt(connection, prior.receipt_id):
            if not protected_request:
                raise ValueError('this frame requires a protected listen with value and request_id')
            return group_delivery.deliver_protected(
                connection, session.session_id, seat, frame, value, request_id,
            )
        if protected_request:
            raise ValueError('this frame is not part of a registered take group')
        return prior.as_result()

    if session.phase != 'active':
        raise StageConflict('new deliveries require an active rehearsal')
    if not session.beats.contains(frame):
        raise ValueError('frame is outside the fixed score interval')

    previous = last_delivered_frame(connection, session.session_id, seat)
    frontier = session.beats.first if previous is None else previous + 1
    if frame < frontier:
        raise RuntimeError('a receipt is missing inside the delivered prefix')
    if frame > frontier:
        return {'status': 'waiting', 'frame': frontier, 'reason': 'earlier_frame'}

    members = get_frozen_sources(connection, session, seat)
    if protected_request:
        group = group_delivery.protected_group(connection, session.session_id, members, frame)
        if group is None:
            raise ValueError('this frame is not part of a registered take group')
        return group_delivery.deliver_protected(
            connection, session.session_id, seat, frame, value, request_id,
        )

    readiness = assess_readiness(connection, session.session_id, frame, members)
    missing = readiness.missing
    if missing:
        return {'status': 'waiting', 'frame': frame, 'reason': 'missing_sources', 'missing': list(missing)}

    origins = [item.as_origin() for item in readiness.evidence]
    value = mix_samples(origin['value'] for origin in origins if origin['kind'] == 'sample')
    receipt = append_receipt(connection, session.session_id, seat, frame, value, origins)
    return receipt.as_result()
