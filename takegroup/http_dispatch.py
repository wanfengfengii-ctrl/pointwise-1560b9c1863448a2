"""HTTP dispatch for the /take-group route on both stations."""

from sqlite3 import Connection

from takegroup import monitor as monitor_store
from takegroup import portable as portable_store


_WRITE_FIELDS = {
    'register': ('group_id', 'request_id', 'source', 'first_frame'),
    'load': ('group_id', 'request_id', 'source', 'first_frame', 'takes'),
    'transfer': ('group_id', 'request_id'),
    'select': ('group_id', 'request_id', 'take_id'),
    'accept': ('group_id', 'request_id', 'proof'),
}

_MONITOR_ACTIONS = {'register', 'load', 'select', 'accept', 'inspect'}
_PORTABLE_ACTIONS = {'load', 'transfer', 'select', 'inspect'}


def _check_fields(role: str, action: str, body: dict) -> None:
    available = _MONITOR_ACTIONS if role == 'monitor' else _PORTABLE_ACTIONS
    if action not in available:
        raise KeyError(f'action not available on the {role} station: {action}')
    if action == 'inspect':
        required = ('session_id', 'group_id')
    else:
        required = ('session_id', *_WRITE_FIELDS[action])
    if action == 'register':
        # policy is optional and fixed on the monitor side.
        optional = ('policy',)
    else:
        optional = ()
    allowed = {*required, *optional}
    missing = [name for name in required if name not in body]
    if missing:
        raise ValueError(f'missing fields: {", ".join(sorted(missing))}')
    unexpected = [name for name in body if name not in allowed and name != 'action']
    if unexpected:
        raise ValueError(f'unexpected fields: {", ".join(sorted(unexpected))}')


def dispatch_take_group(connection: Connection, role: str, body: dict) -> dict:
    action = body.get('action')
    if not isinstance(action, str) or not action.strip():
        raise ValueError('action must be a non-empty string')
    _check_fields(role, action, body)
    arguments = {key: value for key, value in body.items() if key != 'action'}
    if role == 'portable':
        if action == 'load':
            return portable_store.load_takes(connection, **arguments)
        if action == 'transfer':
            return portable_store.transfer(connection, **arguments)
        if action == 'select':
            return portable_store.select(connection, **arguments)
        return portable_store.inspect(connection, **arguments)

    if action == 'register':
        arguments.setdefault('policy', 'first_listen')
        return monitor_store.register(connection, **arguments)
    if action == 'load':
        return monitor_store.load_takes(connection, **arguments)
    if action == 'select':
        return monitor_store.select(connection, **arguments)
    if action == 'accept':
        return monitor_store.accept(connection, **arguments)
    return monitor_store.inspect(connection, **arguments)
