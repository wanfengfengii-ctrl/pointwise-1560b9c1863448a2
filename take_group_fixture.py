import argparse
import json
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from queue import Empty, Queue
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.request import urlopen

from demo import expect, invoke


SESSION = {'session_id': 'two-frames'}
GROUP = {**SESSION, 'group_id': 'g1'}
SPAN = {'source': 'S', 'first_frame': 10}


def sample(value):
    return {'kind': 'sample', 'value': value}


TAKES = [
    {'take_id': 'A', 'frames': [sample(0), sample(9)]},
    {'take_id': 'B', 'frames': [{'kind': 'silence'}, sample(4)]},
    {'take_id': 'C', 'frames': [sample(5), sample(4)]},
]


@contextmanager
def station(directory, role):
    database = directory / f'{role}.sqlite'
    command = [sys.executable, '-B', '-m', 'rehearsal.http_api', '--db', str(database),
               '--port', '0', '--role', role]
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as child:
        lines = Queue()
        reader = Thread(target=lambda: lines.put(child.stdout.readline()), daemon=True)
        reader.start()
        try:
            try:
                address = lines.get(timeout=10).strip()
            except Empty as error:
                raise RuntimeError(f'{role} startup timed out') from error
            if not address.startswith('http://127.0.0.1:'):
                raise RuntimeError(f'{role} did not report its address: {address!r}')
            with urlopen(f'{address}/health', timeout=5) as response:
                expect('station role', json.load(response), {'status': 'ready', 'role': role})
            yield address
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)
            reader.join(timeout=5)


def call(address, route, status=200, **body):
    return invoke(address, route, body, status=status)


def discard_reply(address, route, **body):
    # The transport observes the response, but the operation's caller receives no receipt.
    call(address, route, **body)


def take(address, action, status=200, **body):
    return call(address, 'take-group', status, action=action, **GROUP, **body)


def listen(address, seat, frame, value, request_id, status=200):
    return call(address, 'listen', status, **SESSION, seat=seat, frame=frame,
                value=value, request_id=request_id)


def open_rehearsal(address):
    score = call(address, 'publish', parts=[{'id': 'voice', 'name': '主奏'}],
                 first_frame=9, last_frame=11)
    call(address, 'listen_plan', **SESSION, score_id=score['score_id'],
         seating={'S': 'voice', 'X': 'voice', 'Y': 'voice'},
         sources={'S': [], 'X': ['S'], 'Y': ['S']})
    call(address, 'open', **SESSION)


def prime(address):
    call(address, 'send', **SESSION, source='S', frame=9, conclusion=sample(2))
    for seat in ('X', 'Y'):
        heard = call(address, 'listen', **SESSION, seat=seat, frame=9)
        expect('ordinary first hearing', heard['value'], 2)


def baseline(directory):
    frame = {**SESSION, 'source': 'S', 'frame': 10, 'conclusion': sample(5)}
    with station(directory, 'monitor') as monitor:
        open_rehearsal(monitor)
        with station(directory, 'portable') as portable:
            call(portable, 'send', 404, **frame)
        discard_reply(monitor, 'send', **frame)
        heard = call(monitor, 'listen', 202, **SESSION, seat='X', frame=9)
        expect('frame 9 is still missing', heard['status'], 'waiting')

    with station(directory, 'portable') as portable:
        call(portable, 'listen', 404, **SESSION, seat='X', frame=10)
    with station(directory, 'monitor') as monitor:
        sealed = call(monitor, 'send', **frame)
        expect('ordinary send after lost reply', sealed['conclusion'], sample(5))
        call(monitor, 'send', 409, **{**frame, 'conclusion': sample(0)})
        prime(monitor)
        first = call(monitor, 'listen', **SESSION, seat='X', frame=10)
        expect('ordinary heard value', first['value'], 5)
        closeout = call(monitor, 'finish', **SESSION)
        report = call(monitor, 'report', closeout_id=closeout['closeout_id'])
        expect('ordinary closeout receipt', report['seats']['X']['deliveries'][-1], first)
    print(json.dumps({'fixture': 'baseline', 'source': sealed, 'hearing': first}, ensure_ascii=False))


def stage_group(monitor, portable):
    open_rehearsal(monitor)
    take(monitor, 'register', request_id='register', **SPAN)
    take(monitor, 'load', request_id='load', **SPAN, takes=TAKES)
    take(portable, 'load', request_id='load', **SPAN, takes=TAKES)
    call(monitor, 'send', 409, **SESSION, source='S', frame=10, conclusion=sample(5))
    prime(monitor)


def finish_and_verify(monitor, first, winner):
    closeout = call(monitor, 'finish', **SESSION)
    report = call(monitor, 'report', closeout_id=closeout['closeout_id'])
    expect('selected take in closeout', report['take_group']['selected_take_id'], winner)
    frames = next(item['frames'] for item in TAKES if item['take_id'] == winner)
    expect('original typed frames in closeout', report['take_group']['selected_frames'], frames)
    expect('original hearing in closeout', report['seats']['X']['deliveries'][1], first)
    return report


def portable_wins(directory):
    with station(directory, 'monitor') as monitor, station(directory, 'portable') as portable:
        stage_group(monitor, portable)
    decision = {'action': 'select', **GROUP, 'request_id': 'decide', 'take_id': 'A'}
    with station(directory, 'portable') as portable:
        discard_reply(portable, 'take-group', **decision)
    with station(directory, 'monitor') as monitor:
        pending = listen(monitor, 'X', 10, 5, 'premature', 202)
        expect('no receipt before the portable decision arrives', 'receipt_id' in pending, False)
        call(monitor, 'finish', 202, **SESSION)
        with station(directory, 'portable') as portable:
            proof = call(portable, 'take-group', **decision)['proof']
            take(portable, 'transfer', 409, request_id='too-late')
            take(portable, 'select', 409, request_id='decide', take_id='B')
        take(monitor, 'accept', request_id='accept', proof=proof)
        listen(monitor, 'X', 10, 5, 'wrong', 409)
        first = listen(monitor, 'X', 10, 0, 'first')
        expect('portable original take', first['take_basis']['take_ids'], ['A'])
        listen(monitor, 'X', 11, 9, 'next')
        return finish_and_verify(monitor, first, 'A')


def monitor_wins(directory, first_value):
    with station(directory, 'monitor') as monitor, station(directory, 'portable') as portable:
        stage_group(monitor, portable)
        expect('no receipt after load alone',
               'receipt_id' in listen(monitor, 'X', 10, first_value, 'first', 202), False)
        discard_reply(portable, 'take-group', action='transfer', **GROUP, request_id='transfer')
    with station(directory, 'portable') as portable:
        proof = take(portable, 'transfer', request_id='transfer')['proof']
        take(portable, 'select', 409, request_id='too-late', take_id='A')
    with station(directory, 'monitor') as monitor:
        take(monitor, 'accept', request_id='accept', proof=proof)
        first = listen(monitor, 'X', 10, first_value, 'first')
        expect('heard value', first['value'], first_value)
        state = take(monitor, 'inspect')
        policy = state['policy']
        if policy not in ('first_listen', 'explicit'):
            raise ValueError(f'unrecognized policy: {policy!r}')
        if first_value == 5:
            expect('C is the only valid take', state['available_take_ids'], ['C'])
            listen(monitor, 'Y', 10, 0, 'wrong-seat', 409)
            listen(monitor, 'X', 11, 9, 'wrong-frame', 409)
            listen(monitor, 'X', 11, 4, 'next')
            winner = 'C'
            if policy == 'explicit':
                take(monitor, 'select', 409, request_id='cannot-select-A', take_id='A')
                take(monitor, 'select', request_id='choose-C', take_id=winner)
        elif policy == 'explicit':
            expect('A and B remain available', set(state['available_take_ids']), {'A', 'B'})
            expect('early hearing has A and B as basis', set(first['take_basis']['take_ids']), {'A', 'B'})
            call(monitor, 'finish', 202, **SESSION)
            winner = 'B'
            take(monitor, 'select', request_id='choose-B', take_id=winner)
            listen(monitor, 'X', 11, 4, 'next')
        else:
            winner = state['decision']['take_id']
            if winner not in ('A', 'B'):
                raise ValueError(f'expected A or B, got {winner!r}')
            expect('first hearing fixed the take', first['take_basis']['take_ids'], [winner])
            other = 'A' if winner == 'B' else 'B'
            take(monitor, 'select', 409, request_id='too-late', take_id=other)
            listen(monitor, 'X', 11, 9 if winner == 'A' else 4, 'next')
        report = finish_and_verify(monitor, first, winner)
    with station(directory, 'monitor') as monitor:
        expect('same hearing after restart', listen(monitor, 'X', 10, first_value, 'first'), first)
        listen(monitor, 'X', 10, 9, 'first', 409)
        expect('same report after restart', call(monitor, 'report', closeout_id=report['closeout_id']), report)
    return report


def main():
    parser = argparse.ArgumentParser(description='Run real requests against separate loopback stations')
    parser.add_argument('scenario', choices=('baseline', 'feature'))
    args = parser.parse_args()
    if args.scenario == 'baseline':
        with TemporaryDirectory() as temp:
            baseline(Path(temp))
    else:
        for label, exercise in (('portable-first', portable_wins),
                                ('transfer-first-five', lambda path: monitor_wins(path, 5)),
                                ('transfer-first-zero', lambda path: monitor_wins(path, 0))):
            with TemporaryDirectory() as temp:
                print(json.dumps({'scenario': label, 'report': exercise(Path(temp))}, ensure_ascii=False))


if __name__ == '__main__':
    main()
