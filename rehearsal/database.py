import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path


_APPLICATION_ID = 0x59514D58
_SCHEMA_VERSION = 2
_SCHEMA = (
    '''CREATE TABLE scores (
        score_id INTEGER PRIMARY KEY,
        first_frame TEXT NOT NULL,
        last_frame TEXT NOT NULL,
        parts TEXT NOT NULL
    )''',
    '''CREATE TABLE sessions (
        session_id TEXT PRIMARY KEY NOT NULL,
        phase TEXT NOT NULL CHECK (phase IN ('preparing', 'active', 'closed')),
        score_id INTEGER NOT NULL REFERENCES scores(score_id),
        soundcheck TEXT NOT NULL,
        first_frame TEXT,
        last_frame TEXT,
        CHECK ((phase = 'preparing' AND first_frame IS NULL AND last_frame IS NULL)
            OR (phase <> 'preparing' AND first_frame IS NOT NULL AND last_frame IS NOT NULL))
    )''',
    '''CREATE TABLE seats (
        session_id TEXT NOT NULL REFERENCES sessions(session_id),
        seat TEXT NOT NULL,
        part TEXT NOT NULL,
        PRIMARY KEY (session_id, seat)
    )''',
    '''CREATE TABLE listen_sources (
        session_id TEXT NOT NULL,
        seat TEXT NOT NULL,
        position INTEGER NOT NULL CHECK (position >= 0),
        source TEXT NOT NULL CHECK (source <> seat),
        PRIMARY KEY (session_id, seat, position),
        UNIQUE (session_id, seat, source),
        FOREIGN KEY (session_id, seat) REFERENCES seats(session_id, seat) ON DELETE CASCADE,
        FOREIGN KEY (session_id, source) REFERENCES seats(session_id, seat) ON DELETE CASCADE
    )''',
    '''CREATE TABLE source_frames (
        session_id TEXT NOT NULL,
        source TEXT NOT NULL,
        frame TEXT NOT NULL,
        kind TEXT NOT NULL,
        value TEXT,
        PRIMARY KEY (session_id, source, frame),
        FOREIGN KEY (session_id, source) REFERENCES seats(session_id, seat),
        CHECK ((kind = 'sample' AND value IS NOT NULL) OR (kind = 'silence' AND value IS NULL))
    )''',
    '''CREATE TABLE deliveries (
        receipt_id INTEGER PRIMARY KEY,
        session_id TEXT NOT NULL,
        seat TEXT NOT NULL,
        frame TEXT NOT NULL,
        value INTEGER NOT NULL CHECK (value BETWEEN -128 AND 127),
        sources TEXT NOT NULL,
        UNIQUE (session_id, seat, frame),
        FOREIGN KEY (session_id, seat) REFERENCES seats(session_id, seat)
    )''',
    'CREATE INDEX delivery_seat_order ON deliveries (session_id, seat, receipt_id)',
    'CREATE INDEX delivery_session_order ON deliveries (session_id, receipt_id)',
    '''CREATE TABLE closeouts (
        closeout_id INTEGER PRIMARY KEY,
        session_id TEXT NOT NULL UNIQUE REFERENCES sessions(session_id),
        first_frame TEXT NOT NULL,
        last_frame TEXT NOT NULL,
        members TEXT NOT NULL
    )''',
    '''CREATE TABLE take_groups (
        session_id TEXT NOT NULL REFERENCES sessions(session_id),
        group_id TEXT NOT NULL,
        source TEXT NOT NULL,
        first_frame INTEGER NOT NULL,
        last_frame INTEGER NOT NULL,
        policy TEXT NOT NULL CHECK (policy IN ('first_listen', 'explicit')),
        takes TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('loaded', 'transferred', 'selected')),
        decision TEXT,
        decision_role TEXT,
        decision_request_id TEXT,
        compatible_take_ids TEXT,
        PRIMARY KEY (session_id, group_id)
    )''',
    '''CREATE TABLE take_requests (
        session_id TEXT NOT NULL,
        request_id TEXT NOT NULL,
        action TEXT NOT NULL,
        params TEXT NOT NULL,
        response TEXT NOT NULL,
        PRIMARY KEY (session_id, request_id)
    )''',
    '''CREATE TABLE group_deliveries (
        receipt_id INTEGER PRIMARY KEY REFERENCES deliveries(receipt_id),
        session_id TEXT NOT NULL,
        group_id TEXT NOT NULL,
        seat TEXT NOT NULL,
        frame INTEGER NOT NULL,
        request_id TEXT NOT NULL,
        take_ids TEXT NOT NULL,
        UNIQUE (session_id, seat, request_id)
    )''',
    '''CREATE TABLE portable_groups (
        session_id TEXT NOT NULL,
        group_id TEXT NOT NULL,
        source TEXT NOT NULL,
        first_frame INTEGER NOT NULL,
        last_frame INTEGER NOT NULL,
        takes TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('loaded', 'transferred', 'selected')),
        decision TEXT,
        decision_request_id TEXT,
        PRIMARY KEY (session_id, group_id)
    )''',
    '''CREATE TABLE portable_requests (
        session_id TEXT NOT NULL,
        request_id TEXT NOT NULL,
        action TEXT NOT NULL,
        params TEXT NOT NULL,
        response TEXT NOT NULL,
        PRIMARY KEY (session_id, request_id)
    )''',
    '''CREATE TABLE portable_sessions (
        session_id TEXT PRIMARY KEY NOT NULL
    )''',
)


def open_database(path: str | Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path, timeout=5, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute('PRAGMA foreign_keys = ON')
    return connection


@contextmanager
def write_transaction(connection: sqlite3.Connection):
    connection.execute('BEGIN IMMEDIATE')
    try:
        yield connection
        connection.commit()
    except BaseException:
        connection.rollback()
        raise


def initialize_database(path: str | Path) -> None:
    with closing(open_database(path)) as connection, write_transaction(connection):
        application = connection.execute('PRAGMA application_id').fetchone()[0]
        version = connection.execute('PRAGMA user_version').fetchone()[0]
        if (application, version) == (_APPLICATION_ID, _SCHEMA_VERSION):
            return
        occupied = connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*' LIMIT 1",
        ).fetchone()
        if application or version or occupied is not None:
            raise RuntimeError('database does not have a supported rehearsal schema')
        for statement in _SCHEMA:
            connection.execute(statement)
        connection.execute(f'PRAGMA application_id = {_APPLICATION_ID}')
        connection.execute(f'PRAGMA user_version = {_SCHEMA_VERSION}')
