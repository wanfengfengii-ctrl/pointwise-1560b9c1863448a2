import json
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from rehearsal.http_api import create_server
from tests.test_http import request


PART = [{'id': 'voice', 'name': '主奏'}]
SEATING = {'S': 'voice', 'X': 'voice', 'Y': 'voice'}
SOURCES = {'S': [], 'X': ['S'], 'Y': ['S']}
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
def running(database, role='monitor'):
    with create_server(database, role=role) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01})
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}'
        finally:
            server.shutdown()
            thread.join()


class TakeGroupCase(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory(prefix='yuqiao-take-'))
        self.dir = Path(directory)
        self.database = self.dir / 'monitor.sqlite'
        self.portable_db = self.dir / 'portable.sqlite'
        self.base = self.enterContext(running(self.database))
        self.portable = self.enterContext(running(self.portable_db, 'portable'))

    def call(self, route, expected=200, **body):
        status, result = request(self.base, route, body)
        self.assertEqual(status, expected, result)
        return result

    def pcall(self, route, expected=200, **body):
        status, result = request(self.portable, route, body)
        self.assertEqual(status, expected, result)
        return result

    def take(self, action, expected=200, station=None, **body):
        base = self.base if station is None else self.portable
        status, result = request(base, 'take-group', {'action': action, **GROUP, **body})
        self.assertEqual(status, expected, result)
        return result

    def open_rehearsal(self):
        score = self.call('publish', parts=PART, first_frame=9, last_frame=11)
        self.call('listen_plan', score_id=score['score_id'], seating=SEATING, sources=SOURCES, **SESSION)
        self.call('open', **SESSION)

    def prime(self):
        self.call('send', **SESSION, source='S', frame=9, conclusion=sample(2))
        for seat in ('X', 'Y'):
            heard = self.call('listen', **SESSION, seat=seat, frame=9)
            self.assertEqual(heard['value'], 2)

    def stage(self, policy='first_listen'):
        self.open_rehearsal()
        self.take('register', request_id='register', **SPAN, policy=policy)
        self.take('load', request_id='load', **SPAN, takes=TAKES)
        self.take('load', station='portable', request_id='load', **SPAN, takes=TAKES)
        self.prime()

    def listen(self, seat, frame, value, request_id, expected=200):
        return self.call('listen', expected, **SESSION, seat=seat, frame=frame,
                         value=value, request_id=request_id)


class HealthTests(TakeGroupCase):
    def test_roles_advertised(self):
        from urllib.request import urlopen
        with urlopen(f'{self.base}/health', timeout=5) as response:
            self.assertEqual(json.load(response), {'status': 'ready', 'role': 'monitor'})
        with urlopen(f'{self.portable}/health', timeout=5) as response:
            self.assertEqual(json.load(response), {'status': 'ready', 'role': 'portable'})

    def test_portable_rejects_ordinary_routes(self):
        self.pcall('send', 404, **SESSION, source='S', frame=10, conclusion=sample(1))
        self.pcall('listen', 404, **SESSION, seat='X', frame=10)
        self.pcall('take-group', 404, action='register', request_id='r', **SPAN)


class RegistrationTests(TakeGroupCase):
    def test_protected_frames_cannot_be_sent_and_load_must_match(self):
        self.open_rehearsal()
        self.take('register', request_id='register', **SPAN)
        for frame in (10, 11):
            self.call('send', 409, **SESSION, source='S', frame=frame, conclusion=sample(5))
        self.take('load', 409, request_id='bad', source='S', first_frame=11, takes=TAKES)
        changed = [dict(item) for item in TAKES]
        changed[0] = {'take_id': 'A', 'frames': [sample(1), sample(9)]}
        self.take('load', request_id='load', **SPAN, takes=TAKES)
        self.take('load', 409, request_id='other', **SPAN, takes=changed)
        # Replaying the same successful request id with the same params returns the original answer.
        again = self.take('load', request_id='load', **SPAN, takes=TAKES)
        self.assertEqual(again['status'], 'loaded')
        self.take('load', 409, request_id='load', **SPAN, takes=changed)

    def test_registration_requires_active_session_and_score_frames(self):
        self.open_rehearsal()
        self.take('register', 409, request_id='early', source='S', first_frame=11)
        self.take('register', 404, request_id='ghost', source='Z', first_frame=10)
        self.call('take-group', 404, action='inspect', **GROUP)

    def test_one_group_per_session_and_bad_manifest(self):
        self.stage()
        self.call('take-group', 409, action='register', **GROUP,
                  request_id='second', source='S', first_frame=10)
        self.take('load', 400, request_id='empty', **SPAN, takes=[])
        self.take('load', 400, request_id='dup', **SPAN,
                  takes=[TAKES[0], {'take_id': 'A', 'frames': [sample(0), sample(9)]}])
        self.take('load', 400, request_id='short', **SPAN,
                  takes=[{'take_id': 'A', 'frames': [sample(0)]}])

    def test_successful_request_ids_replay_with_full_original_response(self):
        self.open_rehearsal()
        body = {'action': 'register', **GROUP, 'request_id': 'register', **SPAN}
        first = self.call('take-group', **body)
        replay = self.call('take-group', **body)
        self.assertEqual(replay, first)
        changed = {**body, 'first_frame': 11}
        self.assertEqual(self.call('take-group', 409, **changed)['error'], 'conflict')
        load_body = {'action': 'load', **GROUP, 'request_id': 'load', **SPAN, 'takes': TAKES}
        loaded = self.call('take-group', **load_body)
        self.assertEqual(self.call('take-group', **load_body), loaded)
        # A request id that only saw failures leaves no success record.
        bad = {'action': 'load', **GROUP, 'request_id': 'recycled',
               'source': 'X', 'first_frame': 10, 'takes': TAKES}
        self.assertEqual(self.call('take-group', 409, **bad)['error'], 'conflict')
        good = {**bad, 'source': 'S'}
        self.assertEqual(self.call('take-group', **good)['status'], 'loaded')


class PortableTests(TakeGroupCase):
    def test_transfer_and_select_are_mutually_exclusive_with_replays(self):
        self.stage()
        proof = self.take('transfer', station='portable', request_id='transfer')['proof']
        self.assertEqual(proof['kind'], 'transferred')
        self.take('transfer', 409, station='portable', request_id='late')
        self.take('select', 409, station='portable', request_id='late', take_id='A')
        # The original request id still returns the original proof.
        again = self.take('transfer', station='portable', request_id='transfer')
        self.assertEqual(again['proof'], proof)
        inspection = self.take('inspect', station='portable')
        self.assertEqual(inspection['decision'], {'kind': 'transferred'})

    def test_portable_select_proof_is_verifiable(self):
        self.stage()
        proof = self.take('select', station='portable', request_id='decide', take_id='B')['proof']
        self.take('accept', request_id='accept', proof=proof)
        state = self.take('inspect')
        self.assertEqual(state['decision'], {'kind': 'selected', 'take_id': 'B'})
        self.assertEqual(state['available_take_ids'], ['B'])
        # A second, conflicting proof cannot replace an accepted decision.
        other = self.take('select', 409, station='portable', request_id='nope', take_id='A')
        self.assertEqual(other['error'], 'conflict')

    def test_accept_rejects_wrong_group_and_manifest(self):
        self.stage()
        proof = self.take('transfer', station='portable', request_id='transfer')['proof']
        wrong_group = {**proof, 'group_id': 'other'}
        self.take('accept', 409, request_id='g1', proof=wrong_group)
        wrong_manifest = {**proof, 'takes': TAKES[:2]}
        self.take('accept', 409, request_id='g2', proof=wrong_manifest)
        self.take('accept', 400, request_id='g3', proof={'kind': 'transferred'})


class FirstListenPolicyTests(TakeGroupCase):
    def test_pending_until_proof_then_first_hearing_decides(self):
        self.stage()
        pending = self.listen('X', 10, 0, 'first', 202)
        self.assertNotIn('receipt_id', pending)
        self.assertEqual(pending['reason'], 'pending_take_group')
        self.call('finish', 202, **SESSION)
        proof = self.take('transfer', station='portable', request_id='transfer')['proof']
        self.take('accept', request_id='accept', proof=proof)
        first = self.listen('X', 10, 0, 'first')
        state = self.take('inspect')
        self.assertEqual(state['policy'], 'first_listen')
        winner = state['decision']['take_id']
        self.assertIn(winner, ('A', 'B'))
        self.assertEqual(first['take_basis']['take_ids'], [winner])
        # The teacher cannot settle an already settled group.
        self.take('select', 409, request_id='too-late', take_id='C')
        second_value = 9 if winner == 'A' else 4
        self.listen('X', 11, second_value, 'next')
        # Same request id with a changed value conflicts.
        self.listen('X', 10, 5, 'first', 409)
        closeout = self.call('finish', **SESSION)
        report = self.call('report', closeout_id=closeout['closeout_id'])
        self.assertEqual(report['take_group']['selected_take_id'], winner)
        self.assertEqual(report['seats']['X']['deliveries'][1], first)

    def test_value_five_pins_take_c_even_under_first_listen(self):
        self.stage()
        proof = self.take('transfer', station='portable', request_id='transfer')['proof']
        self.take('accept', request_id='accept', proof=proof)
        first = self.listen('X', 10, 5, 'first')
        state = self.take('inspect')
        self.assertEqual(state['decision'], {'kind': 'selected', 'take_id': 'C'})
        self.assertEqual(first['take_basis']['take_ids'], ['C'])
        self.listen('Y', 10, 0, 'wrong-seat', 409)
        self.listen('X', 11, 9, 'wrong-frame', 409)
        self.listen('X', 11, 4, 'next')


class ExplicitPolicyTests(TakeGroupCase):
    def test_hearings_narrow_candidates_until_teacher_selects(self):
        self.stage(policy='explicit')
        proof = self.take('transfer', station='portable', request_id='transfer')['proof']
        self.take('accept', request_id='accept', proof=proof)
        first = self.listen('X', 10, 0, 'first')
        self.assertEqual(set(first['take_basis']['take_ids']), {'A', 'B'})
        state = self.take('inspect')
        self.assertEqual(state['decision'], {'kind': 'transferred'})
        self.assertEqual(set(state['available_take_ids']), {'A', 'B'})
        self.call('finish', 202, **SESSION)
        # A take outside the surviving candidates conflicts.
        self.take('select', 409, request_id='choose-c', take_id='C')
        self.take('select', request_id='choose-b', take_id='B')
        self.take('select', 409, request_id='choose-a', take_id='A')
        second = self.listen('X', 11, 4, 'next')
        self.assertEqual(second['take_basis']['take_ids'], ['B'])
        self.assertEqual(second['sources'][-1], {'source': 'S', 'kind': 'sample', 'value': 4})
        closeout = self.call('finish', **SESSION)
        report = self.call('report', closeout_id=closeout['closeout_id'])
        self.assertEqual(report['take_group']['selected_take_id'], 'B')
        self.assertEqual(report['take_group']['decision_origin'],
                         {'role': 'monitor', 'request_id': 'choose-b'})

    def test_explicit_single_candidate_still_needs_teacher(self):
        self.stage(policy='explicit')
        proof = self.take('transfer', station='portable', request_id='transfer')['proof']
        self.take('accept', request_id='accept', proof=proof)
        first = self.listen('X', 10, 5, 'first')
        self.assertEqual(first['take_basis']['take_ids'], ['C'])
        state = self.take('inspect')
        self.assertEqual(state['decision'], {'kind': 'transferred'})
        self.assertEqual(state['available_take_ids'], ['C'])
        self.call('finish', 202, **SESSION)
        self.take('select', request_id='choose-c', take_id='C')
        self.listen('X', 11, 4, 'next')
        self.call('finish', **SESSION)


class RestartTests(TakeGroupCase):
    def test_request_id_cannot_move_to_another_frame(self):
        self.stage()
        proof = self.take('transfer', station='portable', request_id='transfer')['proof']
        self.take('accept', request_id='accept', proof=proof)
        self.listen('X', 10, 0, 'held')
        # The same request id reused on the other frame conflicts.
        self.listen('X', 11, 9, 'held', 409)

    def test_pending_state_and_receipts_survive_restart(self):
        self.stage()
        proof = self.take('transfer', station='portable', request_id='transfer')['proof']
        self.take('accept', request_id='accept', proof=proof)
        first = self.listen('X', 10, 5, 'first')
        with running(self.portable_db, 'portable') as restarted:
            status, body = request(restarted, 'take-group',
                                   {'action': 'inspect', **GROUP})
            self.assertEqual(status, 200)
            self.assertEqual(body['decision'], {'kind': 'transferred'})
        with running(self.database) as restarted:
            status, body = request(restarted, 'listen',
                                   {**SESSION, 'seat': 'X', 'frame': 10, 'value': 5,
                                    'request_id': 'first'})
            self.assertEqual(status, 200)
            self.assertEqual(body, first)
            status, body = request(restarted, 'listen',
                                   {**SESSION, 'seat': 'X', 'frame': 10, 'value': 9,
                                    'request_id': 'first'})
            self.assertEqual(status, 409)


if __name__ == '__main__':
    unittest.main()
