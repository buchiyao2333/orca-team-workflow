"""Offline integration checks for boundaries #2, #4 and #6.

``git`` and ``orca`` are exercised through fixed PATH stubs created in a
temporary directory, so a clean machine with neither tool still runs every
test (0 skipped). The gateway drill binds ``127.0.0.1:0`` only and refuses the
example reserved ports ``18080`` / ``19222`` / ``14040``. Nothing here enables
production: ``contracts/policy.json`` stays ``production_enabled=false``.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import socket
import stat
import sys
import tempfile
import unittest
from unittest import mock

import bootstrap

from gate import git_collector, orca_probe
from gate.gateway_drill import (DrillServer, FORBIDDEN_PORTS, GatewayGuardClient,
                                GatewayState, PAUSE_KEEP_CONNECTION)
from gate.scope import summarize
from gate.types import GateError
from test_minimal_loop import CONTENT, POLICY, isolated

GIT_STUB = r'''
import os, sys
args = sys.argv[1:]
head = "a" * 40
def emit(data):
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()
    raise SystemExit(0)
if "rev-parse" in args:
    if "--is-inside-work-tree" in args:
        print("true"); raise SystemExit(0)
    if "--is-shallow-repository" in args:
        print("false"); raise SystemExit(0)
    if "--verify" in args:
        print(head); raise SystemExit(0)
if "log" in args:
    if os.environ.get("GIT_STUB_FAIL") == "1":
        sys.stderr.write("stub log failure")
        raise SystemExit(128)
    header = b"\x01" + head.encode() + b"\x1f1700000000\x1f\x1fstub commit"
    if "--numstat" in args:
        payload = (header + b"\x00"
                   + b"1\t0\tnew.md\x00"
                   + b"0\t0\t\x00notes.md\x00guide.md\x00"
                   + b"3\t0\t\x00guide.md\x00copy.md\x00"
                   + b"0\t1\told.md\x00")
        emit(payload)
    payload = (header + b"\x00"
               + b"A\x00new.md\x00"
               + b"R100\x00notes.md\x00guide.md\x00"
               + b"C100\x00guide.md\x00copy.md\x00"
               + b"D\x00old.md\x00")
    emit(payload)
print("")
'''

ORCA_STUB = r'''
import json
payload = {"ok": True, "result": {"workers": [{
    "dispatchId": "ctx_stub0001",
    "taskId": "task_stub0001",
    "sessionId": "sid-stub",
    "role": "developer",
    "version": "v1",
    "agent": "stub/agent"
}], "warnings": []}}
print(json.dumps(payload))
'''


def _remove_readonly(func, path, exc_info):
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        pass


class StubPathMixin:
    def make_stub_bin(self, name, source):
        folder = Path(tempfile.mkdtemp(prefix='stub-bin-', dir=str(self.tmp)))
        script = folder / (name + '_stub.py')
        script.write_text(source, encoding='utf-8', newline='\n')
        shim = folder / (name + '.cmd')
        shim.write_text('@echo off\r\n"{}" "{}" %*\r\n'.format(sys.executable, script),
                        encoding='utf-8', newline='\n')
        return folder


class GitCollectorTests(StubPathMixin, unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='boundary-git-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = self.make_stub_bin('git', GIT_STUB)
        self.repo = self.tmp / 'repo-a'
        self.repo.mkdir()

    def patch_path(self):
        env = dict(os.environ)
        env['PATH'] = str(self.bin) + os.pathsep + env.get('PATH', '')
        return mock.patch.dict(os.environ, {'PATH': env['PATH']})

    def test_git_collector_parses_rename_copy_delete_from_path_stub(self):
        with self.patch_path():
            collected = git_collector.collect_repo(self.repo, 'repo-a')
        self.assertFalse(collected['incomplete'], collected['warnings'])
        self.assertEqual(collected['head'], 'a' * 40)
        self.assertEqual(len(collected['commits']), 1)
        by_flags = {}
        for event in collected['events']:
            by_flags.setdefault(tuple(sorted(event['flags'])), []).append(event)
        self.assertEqual(len(collected['events']), 4)
        rename = [e for e in collected['events'] if e['flags'].get('rename')][0]
        self.assertEqual((rename['a_path'], rename['b_path'], rename['adds'], rename['deletes']),
                         ('notes.md', 'guide.md', 0, 0))
        copy = [e for e in collected['events'] if e['flags'].get('copy')][0]
        self.assertEqual((copy['a_path'], copy['b_path'], copy['adds'], copy['deletes']),
                         ('guide.md', 'copy.md', 3, 0))
        delete = [e for e in collected['events'] if e['a_path'] == 'old.md'][0]
        self.assertEqual((delete['b_path'], delete['deletes']), (None, 1))
        added = [e for e in collected['events'] if e['a_path'] is None and e['b_path'] == 'new.md'][0]
        self.assertEqual(added['adds'], 1)

        events = git_collector.to_scope_events(collected)
        body = summarize(events, {'history_complete': not collected['incomplete'], 'logic': False})
        self.assertTrue(body['renamed'])
        self.assertEqual(body['required_roles'], ['developer', 'tester', 'reviewer'])
        self.assertIn(['repo-a', 'new.md'], body['paths'])

    def test_git_collector_failed_log_is_incomplete(self):
        with self.patch_path(), mock.patch.dict(os.environ, {'GIT_STUB_FAIL': '1'}):
            collected = git_collector.collect_repo(self.repo, 'repo-a')
        self.assertTrue(collected['incomplete'])
        self.assertTrue(any('git log failed' in warning for warning in collected['warnings']))

    def test_cross_repo_case_collision_marks_incomplete(self):
        repo_b = self.tmp / 'repo-b'
        repo_b.mkdir()
        with self.patch_path():
            collected = git_collector.collect_repositories([
                {'repo_id': 'repo-a', 'path': self.repo},
                {'repo_id': 'repo-b', 'path': repo_b},
            ])
        # Same stub paths from two repositories collide case-insensitively.
        self.assertTrue(collected['incomplete'])
        self.assertTrue(any('collision' in warning for warning in collected['warnings']))
        self.assertTrue(all(e['flags'].get('ambiguous') for e in collected['events']))

    def test_collect_repositories_rejects_duplicate_ids(self):
        with self.assertRaises(GateError) as caught:
            git_collector.collect_repositories([
                {'repo_id': 'same', 'path': self.repo},
                {'repo_id': 'same', 'path': self.repo},
            ])
        self.assertEqual(caught.exception.code, 21)


_REAL_SHAPE = {
    'id': 'probe-demo',
    'ok': True,
    'result': {
        'workers': [{
            'dispatchId': 'ctx_demo0001',
            'taskId': 'task_demo0001',
            'runId': 'run_demo',
            'workerState': 'succeeded',
            'dispatchStatus': 'dispatched',
            'agentTerminalHandle': 'structworker_demo',
            'terminalState': 'released',
            'coordinatedFrom': None,
            'resource': {
                'terminalHandle': 'structworker_demo',
                'endpointIncarnation': 'structured:11111111-2222-3333-4444-555555555555',
                'originDispatchId': 'ctx_demo0001',
                'priorOwnerDispatchIds': [],
                'recoveryAttemptCount': 0,
            },
            'projection': {
                'dispatchId': 'ctx_demo0001',
                'taskId': 'task_demo0001',
                'role': 'worker',
                'provider': {'id': 'claude', 'model': 'flash-example'},
                'liveness': {'verdict': 'exited'},
            },
        }],
        'scope': {'source': 'all'},
        'page': {'limit': 20, 'total': 1, 'hasMore': False},
        'warnings': [],
    },
}


def _records(version='v1'):
    return [
        {'role': 'developer', 'dispatch_id': 'ctx_dev', 'session_id': 'sid-dev',
         'version': version, 'task_id': 'task-1'},
        {'role': 'tester', 'dispatch_id': 'ctx_tst', 'session_id': 'sid-tst',
         'version': version, 'task_id': 'task-1'},
        {'role': 'reviewer', 'dispatch_id': 'ctx_rev', 'session_id': 'sid-rev',
         'version': version, 'task_id': 'task-1'},
    ]


def _receipts(version='v1', times=None):
    times = times or ['2026-12-22T01:00:00+00:00',
                      '2026-12-22T01:05:00+00:00',
                      '2026-12-22T01:10:00+00:00']
    return [
        {'role': 'developer', 'dispatch_id': 'ctx_dev', 'session_id': 'sid-dev',
         'version': version, 'committed_at': times[0], 'commitment': 'a' * 64},
        {'role': 'tester', 'dispatch_id': 'ctx_tst', 'session_id': 'sid-tst',
         'version': version, 'committed_at': times[1], 'commitment': 'b' * 64},
        {'role': 'reviewer', 'dispatch_id': 'ctx_rev', 'session_id': 'sid-rev',
         'version': version, 'committed_at': times[2], 'commitment': 'c' * 64},
    ]


class OrcaProbeTests(StubPathMixin, unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='boundary-orca-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = self.make_stub_bin('orca', ORCA_STUB)

    def patch_path(self):
        env = dict(os.environ)
        env['PATH'] = str(self.bin) + os.pathsep + env.get('PATH', '')
        return mock.patch.dict(os.environ, {'PATH': env['PATH']})

    def test_probe_parses_full_authoritative_record(self):
        parsed = orca_probe.parse_worker_list(json.dumps(_REAL_SHAPE))
        record = parsed['records'][0]
        self.assertEqual(record['dispatch_id'], 'ctx_demo0001')
        self.assertEqual(record['task_id'], 'task_demo0001')
        self.assertEqual(record['session_id'], '11111111-2222-3333-4444-555555555555')
        self.assertEqual(record['role'], 'worker')
        self.assertEqual(record['agent'], 'claude/flash-example')
        self.assertEqual(record['reuse_markers'], ())

        reused = json.loads(json.dumps(_REAL_SHAPE))
        worker = reused['result']['workers'][0]
        worker['resource']['originDispatchId'] = 'ctx_older'
        worker['resource']['priorOwnerDispatchIds'] = ['ctx_older']
        worker['resource']['recoveryAttemptCount'] = 1
        markers = orca_probe.parse_worker_list(reused)['records'][0]['reuse_markers']
        self.assertIn('originDispatchId', markers)
        self.assertIn('priorOwnerDispatchIds', markers)
        self.assertIn('recoveryAttemptCount', markers)

    def test_orca_worker_list_path_stub_is_read_only(self):
        with self.patch_path():
            result = orca_probe.probe_worker_list(limit=3)
        self.assertTrue(result['available'], result)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['command'][1:3], ['orchestration', 'worker-list'])
        self.assertEqual(result['records'][0]['dispatch_id'], 'ctx_stub0001')
        source = Path(orca_probe.__file__).read_text(encoding='utf-8')
        for forbidden in ('worker-start', 'worker-stop', 'worker-keep-open',
                          'orchestration send', 'orchestration reply',
                          'terminal create', 'terminal split'):
            self.assertNotIn(forbidden, source)
        self.assertIn('worker-list', source)

    def test_triparty_receipts_accept_three_independent_roles(self):
        evidence = orca_probe.verify_triparty_receipts(_records(), _receipts())
        self.assertTrue(evidence['verified'])
        self.assertEqual(evidence['version'], 'v1')
        self.assertEqual(evidence['order'], ['developer', 'tester', 'reviewer'])
        self.assertEqual(evidence['authority']['tester'],
                         {'dispatch_id': 'ctx_tst', 'session_id': 'sid-tst', 'task_id': 'task-1'})
        mapped = orca_probe.verify_triparty_receipts(
            {r['role']: r for r in _records()}, {r['role']: r for r in _receipts()})
        self.assertTrue(mapped['verified'])

    def test_triparty_receipt_rejections(self):
        cases = []
        def add(name, code, mutate):
            cases.append((name, code, mutate))

        add('record_resume', 24, lambda records, receipts: records[0].update(resume=True))
        add('record_fork', 24, lambda records, receipts: records[0].update(fork=True))
        add('record_retry', 24, lambda records, receipts: records[0].update(retry_of='ctx_old'))
        add('record_prior_owner', 24, lambda records, receipts: records[0].update(priorOwnerDispatchIds=['ctx_old']))
        add('receipt_resume', 24, lambda records, receipts: receipts[0].update(resume=True))
        add('same_session', 24, lambda records, receipts: (records[1].update(session_id='sid-dev'),
                                                           receipts[1].update(session_id='sid-dev')))
        add('same_dispatch', 24, lambda records, receipts: (receipts[1].update(dispatch_id='ctx_dev'),
                                                            receipts[1].update(session_id='sid-dev')))
        add('version_mismatch', 24, lambda records, receipts: receipts[1].update(version='v2'))
        add('missing_record', 21, lambda records, receipts: records[1].update(dispatch_id='ctx_other'))
        add('empty_commitment', 21, lambda records, receipts: receipts[2].update(commitment=''))
        add('record_missing_sid', 21, lambda records, receipts: records[0].pop('session_id'))
        add('record_missing_role', 21, lambda records, receipts: records[0].pop('role'))
        add('record_missing_version', 21, lambda records, receipts: records[0].pop('version'))
        add('record_missing_task', 21, lambda records, receipts: records[0].pop('task_id'))
        add('record_task_mismatch', 24, lambda records, receipts: records[1].update(task_id='task-2'))
        add('receipt_task_mismatch', 24, lambda records, receipts: receipts[0].update(task_id='task-2'))
        add('renormalized_reuse', 24, lambda records, receipts: records[0].update(reuse_markers=('resume',)))
        for name, code, mutate in cases:
            with self.subTest(mutation=name):
                records, receipts = _records(), _receipts()
                mutate(records, receipts)
                with self.assertRaises(GateError) as caught:
                    orca_probe.verify_triparty_receipts(records, receipts)
                self.assertEqual(caught.exception.code, code, name)
        with self.subTest(mutation='inverted_order'):
            inverted = _receipts(times=['2026-12-22T01:10:00+00:00',
                                        '2026-12-22T01:05:00+00:00',
                                        '2026-12-22T01:00:00+00:00'])
            with self.assertRaises(GateError) as caught:
                orca_probe.verify_triparty_receipts(_records(), inverted)
            self.assertEqual(caught.exception.code, 24)

    def test_renormalizing_a_worker_record_preserves_reuse_markers(self):
        worker = json.loads(json.dumps(_REAL_SHAPE))['result']['workers'][0]
        worker['resource']['originDispatchId'] = 'ctx_older'
        worker['resource']['priorOwnerDispatchIds'] = ['ctx_older']
        worker['resource']['recoveryAttemptCount'] = 1
        first = orca_probe.normalize_worker(worker)
        self.assertEqual(set(first['reuse_markers']),
                         {'originDispatchId', 'priorOwnerDispatchIds', 'recoveryAttemptCount'})
        second = orca_probe.normalize_worker(dict(first))
        third = orca_probe.normalize_worker(dict(second))
        self.assertEqual(second['reuse_markers'], first['reuse_markers'])
        self.assertEqual(third['reuse_markers'], first['reuse_markers'])


class GatewayDrillTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='boundary-drill-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def drill_state(self, path):
        state = GatewayState(path)
        external, peer = socket.socketpair()
        external.settimeout(1)
        peer.settimeout(1)
        state._test_sockets = (external, peer)
        original_close = state.close
        def close():
            external.close()
            peer.close()
            original_close()
        state.close = close
        ids = {
            'connection': state.register_connection(external, '127.0.0.1:0'),
            'reservation': state.register_reservation('slot-1', 5),
            'action': state.register_pending_action('action-1'),
        }
        return state, ids

    def test_gateway_drill_normal_response_is_verified(self):
        state, _ = self.drill_state(self.tmp / 'normal.sqlite3')
        server = DrillServer('normal')
        endpoint = server.start()
        client = GatewayGuardClient(connect_timeout=2.0, io_timeout=0.5, state=state)
        try:
            outcome = client.check(endpoint['host'], endpoint['port'])
            self.assertEqual((outcome.exit_code, outcome.status), (0, 'verified'))
            self.assertEqual((outcome.retry_count, outcome.probe_count), (0, 0))
            self.assertFalse(outcome.stop_called)
            self.assertTrue(outcome.reservation_kept and outcome.slot_kept and outcome.connection_kept)
            self.assertEqual((server.accepted, server.requests), (1, 1))
            ledger = state.query()
            self.assertEqual((ledger['stop_calls'], ledger['release_calls']), (0, 0))
            self.assertEqual((ledger['reservations_held'], ledger['pending_open']), (1, 1))
        finally:
            server.close()
            client.close()
            state.close()

    def test_gateway_drill_pauses_and_keeps_connection(self):
        for mode, fragment in (('reset', 'disconnect'), ('half_open', 'timeout'), ('unknown', 'status_unknown')):
            with self.subTest(mode=mode):
                state, _ = self.drill_state(self.tmp / ('state-%s.sqlite3' % mode))
                server = DrillServer(mode, hold_seconds=1.0)
                endpoint = server.start()
                client = GatewayGuardClient(connect_timeout=2.0, io_timeout=0.4, state=state)
                try:
                    outcome = client.check(endpoint['host'], endpoint['port'])
                    self.assertEqual(outcome.exit_code, 22)
                    self.assertTrue(outcome.paused)
                    self.assertEqual(outcome.status, PAUSE_KEEP_CONNECTION)
                    self.assertIn(fragment, outcome.reason)
                    self.assertEqual((outcome.retry_count, outcome.probe_count), (0, 0))
                    self.assertFalse(outcome.stop_called)
                    self.assertFalse(client.stop_called)
                    self.assertTrue(outcome.reservation_kept and outcome.slot_kept)
                    self.assertTrue(outcome.connection_kept and outcome.occupancy_kept)
                    self.assertEqual(server.accepted, 1)
                    ledger = state.query()
                    self.assertEqual((ledger['reservations_held'], ledger['slots_held'], ledger['pending_open']), (1, 1, 1))
                    self.assertEqual((ledger['release_calls'], ledger['stop_calls']), (0, 0))
                    self.assertEqual((ledger['retry_count'], ledger['probe_count']), (0, 0))
                    self.assertEqual(ledger['connections_open'], 1)
                    external, peer = state._test_sockets
                    self.assertNotEqual(external.fileno(), -1)
                    external.sendall(b'live')
                    self.assertEqual(peer.recv(4), b'live')
                    peer.sendall(b'kept')
                    self.assertEqual(external.recv(4), b'kept')
                finally:
                    server.close()
                    client.close()
                    state.close()

    def test_gateway_drill_fault_state_is_read_from_the_persistent_ledger(self):
        path = self.tmp / 'independent.sqlite3'
        state, _ = self.drill_state(path)
        server = DrillServer('reset')
        endpoint = server.start()
        client = GatewayGuardClient(connect_timeout=2.0, io_timeout=0.4, state=state)
        try:
            outcome = client.check(endpoint['host'], endpoint['port'])
            self.assertEqual(outcome.exit_code, 22)
            self.assertTrue(outcome.reservation_kept and outcome.slot_kept)
            self.assertTrue(outcome.connection_kept)
            self.assertFalse(outcome.stop_called)
            reopened = GatewayState(path)
            try:
                ledger = reopened.query()
            finally:
                reopened.close()
            self.assertEqual((ledger['reservations_held'], ledger['slots_held'], ledger['pending_open']), (1, 1, 1))
            self.assertEqual(ledger['connections_open'], 1)
            self.assertEqual((ledger['release_calls'], ledger['stop_calls']), (0, 0))
            self.assertEqual((ledger['retry_count'], ledger['probe_count']), (0, 0))
        finally:
            server.close()
            client.close()
            state.close()

    def test_gateway_outcome_is_not_hardcoded_when_ledger_says_released(self):
        state, ids = self.drill_state(self.tmp / 'released.sqlite3')
        for target in ids.values():
            state.record_release(target)
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
        probe.close()
        client = GatewayGuardClient(connect_timeout=0.5, state=state)
        try:
            outcome = client.check('127.0.0.1', port)
            self.assertEqual(outcome.exit_code, 22)
            self.assertTrue(outcome.reason.startswith('connect_failed'))
            self.assertFalse(outcome.reservation_kept)
            self.assertFalse(outcome.slot_kept or outcome.connection_kept)
            self.assertFalse(outcome.stop_called)
            self.assertEqual(state.query()['release_calls'], 3)
            self.assertEqual(state.query()['reservations_held'], 0)
            self.assertEqual(state.query()['pending_open'], 0)
        finally:
            client.close()
            state.close()

    def test_gateway_stop_is_recorded_in_the_ledger(self):
        state, _ = self.drill_state(self.tmp / 'stop.sqlite3')
        client = GatewayGuardClient(state=state)
        try:
            self.assertFalse(client.stop_called)
            client.stop()
            self.assertTrue(client.stop_called)
            self.assertEqual(state.query()['stop_calls'], 1)
        finally:
            client.close()
            state.close()

    def test_gateway_drill_connection_refused_pauses(self):
        state, _ = self.drill_state(self.tmp / 'refused.sqlite3')
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
        probe.close()
        client = GatewayGuardClient(connect_timeout=0.5, state=state)
        try:
            outcome = client.check('127.0.0.1', port)
            self.assertEqual(outcome.exit_code, 22)
            self.assertTrue(outcome.reason.startswith('connect_failed'))
            self.assertEqual(outcome.retry_count, 0)
            self.assertFalse(outcome.stop_called)
            self.assertTrue(outcome.reservation_kept and outcome.slot_kept)
            self.assertTrue(outcome.connection_kept)
            self.assertEqual(state.query()['connections_open'], 1)
            self.assertEqual(state.query()['release_calls'], 0)
        finally:
            client.close()
            state.close()

    def test_gateway_drill_refuses_example_ports_and_remote_hosts(self):
        self.assertIn(18080, FORBIDDEN_PORTS)
        self.assertIn(19222, FORBIDDEN_PORTS)
        self.assertIn(14040, FORBIDDEN_PORTS)
        client = GatewayGuardClient()
        for port in sorted(FORBIDDEN_PORTS):
            with self.assertRaises(GateError) as caught:
                client.check('127.0.0.1', port)
            self.assertEqual(caught.exception.code, 21)
        with self.assertRaises(GateError) as caught:
            client.check('10.0.0.1', 18000)
        self.assertEqual(caught.exception.code, 21)

    def test_gateway_half_open_without_external_connection(self):
        with GatewayState(self.tmp / 'no-external.sqlite3') as state:
            state.register_reservation('slot-1')
            state.register_pending_action('pending-1')
            with DrillServer('half_open', hold_seconds=0.3) as server:
                with GatewayGuardClient(state=state, io_timeout=0.1) as client:
                    result = client.check(server.endpoint['host'], server.endpoint['port'])
                    self.assertEqual(result.exit_code, 22)
                    self.assertFalse(result.connection_kept)
                    self.assertTrue(result.reservation_kept and result.slot_kept)
                    self.assertEqual(state.query()['pending_open'], 1)
                    self.assertEqual(state.query()['connections_open'], 0)
                    self.assertEqual(state.query()['stop_calls'], 0)
                    self.assertEqual(result.retry_count, 0)

    def test_gateway_dead_registered_socket_is_not_kept(self):
        for connection_state in ('unconnected', 'peer_eof'):
            with self.subTest(connection_state=connection_state):
                external = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                peer = None
                if connection_state == 'peer_eof':
                    external.close()
                    external, peer = socket.socketpair()
                    peer.close()
                    external.settimeout(1)
                    self.assertEqual(external.recv(1, socket.MSG_PEEK), b'')
                external.settimeout(0.75)
                try:
                    with GatewayState(self.tmp / ('dead-%s.sqlite3' % connection_state)) as state:
                        state.register_connection(external, '127.0.0.1:0')
                        state.register_reservation('slot-1')
                        state.register_pending_action('pending-1')
                        with DrillServer('half_open', hold_seconds=0.3) as server:
                            with GatewayGuardClient(state=state, io_timeout=0.1) as client:
                                result = client.check(server.endpoint['host'], server.endpoint['port'])
                                self.assertEqual(result.exit_code, 22)
                                self.assertFalse(result.connection_kept)
                                self.assertTrue(result.reservation_kept)
                                self.assertTrue(result.slot_kept)
                                self.assertTrue(result.occupancy_kept)
                                self.assertEqual(external.gettimeout(), 0.75)
                                snapshot = state.query()
                                self.assertEqual(snapshot['pending_open'], 1)
                                self.assertEqual(snapshot['connections_open'], 1)
                                self.assertEqual(snapshot['stop_calls'], 0)
                                self.assertEqual(snapshot['release_calls'], 0)
                                self.assertEqual(result.retry_count, 0)
                finally:
                    external.close()
                    if peer is not None:
                        peer.close()


class ScopeTests(unittest.TestCase):
    def test_rename_never_downgrades_cumulative_three_party_obligation(self):
        def event(n, a=None, b=None, **flags):
            return {'event_id': 'e%d' % n, 'repo_id': 'repo', 'source_ref': 'git:e%d' % n,
                    'a_path': a, 'b_path': b, 'adds': 0, 'deletes': 0, 'flags': flags}

        def candidate(*paths):
            return {'history_complete': True, 'logic': False,
                    'merge_tree': [{'repo_id': 'repo', 'path': p, 'sha': 'a' * 64,
                                    'bytes': len(p), 'kind': 'regular', 'mode': 420}
                                   for p in paths]}

        tiny = [event(1, b='notes.md')]
        self.assertEqual(summarize(tiny, candidate('notes.md'))['required_roles'],
                         ['developer', 'reviewer'])
        renamed = tiny + [event(2, 'notes.md', 'guide.md', rename=True)]
        three = summarize(renamed, candidate('notes.md', 'guide.md'))
        self.assertEqual(three['required_roles'], ['developer', 'tester', 'reviewer'])
        grown = renamed + [event(3, b='extra.md')]
        still_three = summarize(grown, candidate('notes.md', 'guide.md', 'extra.md'))
        self.assertEqual(still_three['required_roles'], ['developer', 'tester', 'reviewer'])
        self.assertTrue(still_three['renamed'])

    def test_real_new_events_invalidate_old_freeze_and_old_approval(self):
        from gate.scope import Scope, assert_current_freeze
        with isolated() as (_, _, conn, _, _):
            scope = Scope(conn)
            tiny = [{'event_id': 'e1', 'repo_id': 'repo', 'source_ref': 'git:e1',
                     'a_path': None, 'b_path': 'notes.md', 'adds': 0, 'deletes': 0, 'flags': {}}]
            rename = [{'event_id': 'e2', 'repo_id': 'repo', 'source_ref': 'git:e2',
                       'a_path': 'notes.md', 'b_path': 'guide.md', 'adds': 0, 'deletes': 0,
                       'flags': {'rename': True}}]
            scope.add_events('delivery-1', tiny)
            frozen = scope.snapshot('delivery-1', (), CONTENT)
            assert_current_freeze(conn, 'delivery-1', frozen.scope_sha)
            conn.execute('INSERT INTO approvals VALUES(?,?,?,?,?,?,?,?,?,?)',
                         ('approval-old', 'owner', 'owner', 'fixture', 'project-1',
                          frozen.scope_sha, POLICY, 'f' * 64, 4102444800000,
                          'trusted-boundary:approval-old'))
            old_revision = conn.execute('SELECT revision FROM scope WHERE scope_id=?',
                                        ('delivery-1',)).fetchone()[0]
            scope.add_events('delivery-1', rename)
            with self.assertRaises(GateError) as caught:
                assert_current_freeze(conn, 'delivery-1', frozen.scope_sha)
            self.assertEqual(caught.exception.code, 24)
            self.assertEqual(conn.execute('SELECT revision FROM scope WHERE scope_id=?',
                                          ('delivery-1',)).fetchone()[0], old_revision + 1)
            current = conn.execute('SELECT snapshot_sha FROM scope WHERE scope_id=?',
                                   ('delivery-1',)).fetchone()[0]
            approval_scope = conn.execute('SELECT scope_sha FROM approvals WHERE approval_id=?',
                                          ('approval-old',)).fetchone()[0]
            self.assertEqual(approval_scope, frozen.scope_sha)
            self.assertNotEqual(approval_scope, current)
            refreshed = scope.snapshot('delivery-1', (), CONTENT)
            body = json.loads(conn.execute('SELECT manifest_json FROM fingerprints WHERE sha=?',
                                           (refreshed.scope_sha,)).fetchone()[0])
            self.assertTrue(body['renamed'])
            self.assertEqual(body['required_roles'], ['developer', 'tester', 'reviewer'])


if __name__ == '__main__':
    unittest.main()