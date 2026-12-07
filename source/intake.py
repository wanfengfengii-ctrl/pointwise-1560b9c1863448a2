from sqlite3 import Connection

from rehearsal.seating import get_seat
from rehearsal.session import StageConflict, read_session
from source.frames import SourceFrame, record_first_conclusion
from source.silence import parse_source_conclusion
from takegroup import TakeGroupConflict
from takegroup import monitor as monitor_store


def send_frame(connection: Connection, session_id, source, frame, conclusion) -> dict:
    session = read_session(connection, session_id)
    if session is None:
        raise KeyError('session not found')
    if session.phase != 'active':
        raise StageConflict('sending requires an active rehearsal')
    get_seat(connection, session.session_id, source)
    if not session.beats.contains(frame):
        raise ValueError('frame is outside the fixed score interval or is not an integer')
    protected = monitor_store.find_session_group(connection, session.session_id, source, frame)
    if protected is not None:
        raise TakeGroupConflict('the two registered frames cannot be sent as ordinary conclusions')
    formal = parse_source_conclusion(conclusion)
    original = record_first_conclusion(connection, SourceFrame(session.session_id, source, frame, formal))
    return original.as_result()
