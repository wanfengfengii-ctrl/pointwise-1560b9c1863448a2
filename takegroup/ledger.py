"""Idempotent request ledgers shared by the two stations.

Only successful (HTTP 200) write requests enter a ledger. Replaying the same
request id with identical parameters returns the stored response; changing the
parameters conflicts. Requests that did not succeed leave no success record.
"""

import json
from sqlite3 import Connection

from score.parts import validate_label
from takegroup import TakeGroupConflict


def check_ledger(connection: Connection, table: str, session_id: object,
                 request_id: object, action: str, params: dict) -> dict | None:
    session_id = validate_label(session_id, 'session_id')
    request_id = validate_label(request_id, 'request_id')
    row = connection.execute(
        f'SELECT action, params, response FROM {table} WHERE session_id = ? AND request_id = ?',
        (session_id, request_id),
    ).fetchone()
    if row is None:
        return None
    if row['action'] != action or json.loads(row['params']) != params:
        raise TakeGroupConflict('request_id was already used with different parameters')
    return json.loads(row['response'])


def record_success(connection: Connection, table: str, session_id: str,
                   request_id: str, action: str, params: dict, response: dict) -> None:
    connection.execute(
        f'INSERT INTO {table} (session_id, request_id, action, params, response) '
        'VALUES (?, ?, ?, ?, ?)',
        (session_id, request_id, action, json.dumps(params, sort_keys=True),
         json.dumps(response, sort_keys=True)),
    )
