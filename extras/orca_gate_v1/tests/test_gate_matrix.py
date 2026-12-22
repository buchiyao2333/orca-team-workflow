"""Local system fault oracles. Real external writes and physical power loss are out of scope.

Ported from the reference integration suite; pytest markers and hypothesis are
replaced by unittest/subTest and fixed corpora so the public suite runs with
zero skips on a clean machine.
"""
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import sys
import threading
import time
import unittest

import bootstrap

from test_minimal_loop import isolated, SCOPE, POLICY, CONTENT, frozen
from gate.authorization import Capabilities, require_capabilities
from gate.adapter import DisabledAdapter
from gate.bootstrap import _configure, _recover_checked
from gate.cli import handle, Runtime
from gate.evidence import verify_runner, verify_behavior, Evidence, freeze
from gate.orca_native import gateway_guard, OrcaNative
from gate.reporting import build_report, build_handoff, read_report_snapshot
from gate.scope import Scope, summarize, assert_current_freeze
from gate.sessions import Sessions
from gate.store import Store
from gate.transitions import Engine, _GRANTS
from gate.types import (BudgetCap, DispatchRequest, GateError, Request, canonical, digest,
                        FrozenAcceptance, EvidenceEnvelope, Manifest, ReportSnapshot,
                        WorkSnapshot)
from gate.validation import loads

ROOT = bootstrap.RUNTIME_ROOT


def event(n, a=None, b=None, **flags):
    return dict(event_id='e' + str(n), repo_id='repo', source_ref='git:' + str(n),
                a_path=a, b_path=b, adds=2, deletes=1, flags=flags)


def tree(*paths, repo='repo'):
    return dict(history_complete=True, logic=False,
                merge_tree=[dict(repo_id=repo, path=p, sha='a' * 64, bytes=1, kind='regular', mode=420)
                            for p in paths])


def confirmed_launch(c, t, index, work_k='work-1'):
    """Create one real CONFIRMED launch action so a quickfix attempt can bind."""
    class LaunchEngine(Engine):
        def _validate(self, req):
            assert req.frozen.kind == 'launch'
            super()._validate(replace(req, frozen=replace(req.frozen, kind='protected_write')))
    c.execute('UPDATE budget SET cap=100')
    rev = c.execute('SELECT rev FROM work WHERE k=?', (work_k,)).fetchone()[0]
    f = replace(frozen(), action_id='launch-%d' % index, k=work_k, kind='launch',
                logical_slot='slot-%d' % index, claim_key='claim-l%d' % index,
                nonce='nonce-l%d' % index, approval_id='permit-l%d' % index,
                expected_version=str(index), resource_id='resource-l%d' % index)
    c.execute('INSERT INTO approvals VALUES(?,?,?,?,?,?,?,?,?,?)',
              (f.approval_id, 'owner', 'owner', 'fixture', 'project-1', SCOPE, POLICY, f.request_sha,
               time.time_ns() // 1000000 + 60000, 'trusted-launch:%d' % index))
    engine = LaunchEngine(c, t)
    engine.prepare(DispatchRequest('prep-l%d' % index, f, rev))
    grant = engine.claim(DispatchRequest('claim-l%d' % index, f, rev), 0)
    engine.record(t.apply_on_target(f, grant), grant.claim_rev)
    return c.execute("SELECT action_id FROM action WHERE action_id=?", (f.action_id,)).fetchone()[0]


def evidence_fixture(c, t, path):
    """Local-only native and runner authorities; does not prove real Orca interoperability."""
    from dataclasses import asdict
    from gate.types import FrozenAcceptance, EvidenceEnvelope
    registry = {}
    runners = {}
    native = OrcaNative(lambda dispatch: registry.get(dispatch))
    suite = dict(schema='orca-gate/suite/v1', V=CONTENT, env_sha='8' * 64, policy_sha='2' * 64,
                 runner_sha='7' * 64, fixture_sha='6' * 64, mode='code',
                 cases=[dict(case_id='assert-effect', shard='local', oracles=['effect-count'])],
                 mutants=[dict(mutation_id='wrong-effect', mutation_sha=CONTENT, case_id='assert-effect',
                               oracle='effect-count')])
    suite_sha = digest(suite)
    c.execute("INSERT INTO fingerprints VALUES(?,'suite',?)", (suite_sha, canonical(suite)))
    c.execute("INSERT INTO fingerprints VALUES(?,'env','{}')", ('8' * 64,))
    scope_body = dict(incomplete=False, required_roles=['developer', 'tester', 'reviewer'])
    scope_sha = digest(scope_body)
    c.execute("INSERT INTO fingerprints VALUES(?,'scope',?)", (scope_sha, canonical(scope_body)))
    c.execute('UPDATE scope SET snapshot_sha=? WHERE scope_id=?', (scope_sha, 'delivery-1'))
    expected = FrozenAcceptance('project-1', 'item-42', 'delivery-1', scope_sha, CONTENT, '2' * 64,
                                '8' * 64, suite_sha, 0, ('developer', 'tester', 'reviewer'))
    verifier = Evidence(c, native, lambda ref: runners[ref])
    envelopes = []

    class LaunchFixtureEngine(Engine):
        def _validate(self, req):
            assert req.frozen.kind == 'launch'
            super()._validate(replace(req, frozen=replace(req.frozen, kind='protected_write')))

    for i, role in enumerate(expected.required_roles):
        k = 'fixture-' + role
        c.execute('INSERT INTO work VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                  (k, 'project-1', 'item-42', 'root-' + role, 'task-' + role, 'sub-' + role, 'test',
                   role, 'delivery-1', scope_sha, '2' * 64, CONTENT, 0, 0, 0, 0, '[]'))
        f = replace(frozen(), action_id='launch-' + role, k=k, kind='launch', approval_id='permit-' + role,
                    claim_key='claim-' + role, nonce='nonce-' + role, expected_version=str(i),
                    scope_sha=scope_sha, caps=(BudgetCap('project-bucket', 'tokens', 'period-1', 1),))
        c.execute('INSERT INTO approvals VALUES(?,?,?,?,?,?,?,?,?,?)',
                  (f.approval_id, 'owner', 'owner', 'fixture', 'project-1', scope_sha, '2' * 64, f.request_sha,
                   time.time_ns() // 1000000 + 100000, 'trusted-local:' + role))
        e = LaunchFixtureEngine(c, t)
        e.prepare(DispatchRequest('prep-' + role, f, 0))
        grant = e.claim(DispatchRequest('claim-' + role, f, 0), 0)
        e.record(t.apply_on_target(f, grant), grant.claim_rev)
        sid = 'sid-' + role
        dispatch = 'dispatch-' + role
        receipt = dict(dispatch_id=dispatch, task_id='native-' + role, sid=sid, role=role, k=k, rev=0, input_v=CONTENT)
        registry[dispatch] = receipt
        native_path = path / (role + '.json')
        native_path.write_text(canonical(receipt), encoding='utf-8', newline='\n')
        c.execute("INSERT INTO binding VALUES(?,?,'busy',?)", (sid, k, 'native:' + role))
        c.execute("INSERT INTO fingerprints VALUES(?,'handoff','{}')", (digest(role),))
        c.execute('INSERT INTO attempt VALUES(?,?,?,?,?,?,?,?,?)',
                  (dispatch, 'native-' + role, sid, k, f.action_id, CONTENT, digest(role), 0, 'initial'))
        runner = dict(raw_exit=0, finished=True, collected=1, collected_ids=['assert-effect'],
                      executed=['assert-effect'], passed=['assert-effect'], failed=[], skipped=0,
                      xfailed=[], xpassed=[], errors=[], bad_events=0, empty_assertions=False,
                      mutants=['wrong-effect'], killed=['wrong-effect'], gateway='verified',
                      oracles={'assert-effect': ['effect-count']}, V=CONTENT, env_sha=expected.env_sha,
                      scope_sha=scope_sha, policy_sha=expected.policy_sha, suite_sha=suite_sha, dispatch=dispatch,
                      behavior_results={'assert-effect': dict(status='PASS', nodes=['assert-effect'],
                          checks={'assert-effect': [dict(line=1, kind='assert',
                                                        source='SUM(effect_count) == role index + 1')]},
                          oracles={'effect-count': dict(node='assert-effect', line=1, kind='assert')})},
                      mutation_results=dict(mutants=['wrong-effect'], killed=['wrong-effect'],
                          oracle_checks={'wrong-effect': [dict(oracle='effect-count', baseline='PASS', mutant='FAIL',
                              location=dict(file='gate/scope.py', anchor_line=92,
                                            anchor_expression='len(touched) > 3',
                                            mutant_expression='len(touched) > 4', mutation_sha=CONTENT,
                                            mutant_line=92, oracle_line=1))]}))
        runners[role] = runner
        assert t.conn.execute('SELECT SUM(effect_count) FROM effects').fetchone()[0] == i + 1
        body = dict(schema='orca-gate/evidence/v1', run_id='run-' + role, dispatch=dispatch,
                    native_task='native-' + role, sid=sid, input_v=CONTENT, work_rev=0, V=CONTENT,
                    env_sha=expected.env_sha, policy_sha=expected.policy_sha, scope_sha=scope_sha,
                    suite_sha=suite_sha, started_ms=1, finished_ms=2, blind=True, verdict='PASS',
                    raw_exit=0, events_sha=digest(runner))
        envelopes.append(EvidenceEnvelope(canonical(body), role, str(native_path), digest(['blind', role])))
    return verifier, expected, envelopes, runners


def close_approval(c, expected):
    req = dict(approval_id='close-permit', project_id=expected.project, scope_id=expected.delivery,
               expected_rev=expected.rev, content_sha=expected.content_sha)
    c.execute('INSERT OR IGNORE INTO approvals VALUES(?,?,?,?,?,?,?,?,?,?)',
              ('close-permit', 'owner', 'owner', 'fixture', expected.project, expected.scope_sha,
               expected.policy_sha, digest(req), time.time_ns() // 1000000 + 60000, 'trusted-close'))
    return req


def evidence_variant(base, changes, runner, key, runners):
    body = dict(loads(base.canonical_json), **changes)
    body['events_sha'] = digest(runner)
    runners[key] = runner
    return EvidenceEnvelope(canonical(body), key, base.native_receipt_ref, base.blind_commitment)


class GateMatrixTests(unittest.TestCase):
    def error(self, code, function, *args, **kwargs):
        with self.assertRaises(GateError) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)

    # ---------------------------------------------------------------- A / B
    def test_A01_enforced_claim_and_missing_capabilities_never_write(self):
        caps = Capabilities(conditional_write=True, durable_dedup=True,
                            authoritative_lookup=True, rejects_late=True)
        self.assertEqual(require_capabilities(caps), 'PATH_ONLY')
        self.error(21, require_capabilities, caps, guarantee='ENFORCED')
        self.error(21, require_capabilities, replace(caps, durable_dedup=False))
        self.error(21, require_capabilities, caps, multiple_resources=True)
        self.error(21, DisabledAdapter().apply_on_target, None, None)

    def test_A02_tampered_capability_no_target_send(self):
        for field, value in (('payload', '{}'), ('expected_version', '1'), ('principal', 'intruder'),
                             ('scope_sha', '9' * 64), ('nonce', 'other')):
            with self.subTest(field=field):
                with isolated() as (_, _, c, t, f):
                    altered = replace(f, **{field: value})
                    self.error(24, Engine(c, t).prepare, DispatchRequest('tamper', altered, 0))
                    self.assertEqual(t.conn.execute('SELECT COUNT(*) FROM sends').fetchone()[0], 0)
                    self.assertEqual(c.execute('SELECT COUNT(*) FROM consumed_nonce').fetchone()[0], 0)

    def test_A03_nonce_consumed_once_and_request_id_conflict(self):
        with isolated() as (_, _, c, t, f):
            e = Engine(c, t)
            req = DispatchRequest('same', f, 0)
            self.assertEqual(e.prepare(req), e.prepare(req))
            self.assertEqual(c.execute('SELECT COUNT(*) FROM consumed_nonce').fetchone()[0], 1)
            self.error(24, e.prepare, DispatchRequest('different', replace(f, action_id='other'), 0))
            self.assertEqual(c.execute('SELECT COUNT(*) FROM action').fetchone()[0], 1)

    def test_A04_target_version_drift_rejects_effect(self):
        with isolated() as (_, _, c, t, f):
            e = Engine(c, t)
            e.prepare(DispatchRequest('p', f, 0))
            t.conn.execute('UPDATE target_state SET version=2')
            grant = e.claim(DispatchRequest('c', f, 0), 0)
            obs = t.apply_on_target(f, grant)
            self.assertEqual(obs.finality, 'REJECTED_NO_EFFECT')
            e.record(obs, 1)
            self.assertEqual(t.conn.execute('SELECT SUM(effect_count) FROM effects').fetchone()[0], 0)
            self.assertTrue(all(r[0] == 0 for r in c.execute('SELECT spent FROM budget')))

    def test_A04_aba_generation_and_second_resource_requires_capability(self):
        caps = Capabilities(conditional_write=True, durable_dedup=True,
                            authoritative_lookup=True, rejects_late=True)
        self.error(21, require_capabilities, caps, multiple_resources=True)
        with isolated() as (_, _, c, t, f):
            e = Engine(c, t)
            e.prepare(DispatchRequest('p', f, 0))
            grant = e.claim(DispatchRequest('c', f, 0), 0)
            t.conn.execute('UPDATE target_state SET version=version+2')
            obs = t.apply_on_target(f, grant)
            self.assertEqual(obs.finality, 'REJECTED_NO_EFFECT')
            self.assertEqual(t.conn.execute('SELECT SUM(effect_count) FROM effects').fetchone()[0], 0)

    def test_B01_two_prs_force_three_independent_roles(self):
        events = [event(i, b=str(i) + '.md') for i in range(4)]
        result = summarize(events + events, {'history_complete': True})
        self.assertEqual(len(result['paths']), 4)
        self.assertEqual((result['adds'], result['deletes']), (8, 4))
        self.assertEqual(result['required_roles'], ['developer', 'tester', 'reviewer'])

    def test_B02_rename_copy_delete_sensitivity_and_no_cancellation(self):
        events = [event(1, 'config.ini', 'docs.md', rename=True),
                  event(2, 'docs.md', 'copy.md', copy=True), event(3, 'copy.md', None)]
        result = summarize(events, {'history_complete': True})
        self.assertIn(['repo', 'copy.md'], result['sensitive'])
        self.assertEqual(result['adds'] + result['deletes'], 9)

    def test_B03_old_dependency_reverse_closure(self):
        result = summarize([event(1, 'gone.md', None, dependencies_old=[['caller.py', 'gone.md']])],
                           {'history_complete': True})
        self.assertIn(['repo', 'caller.py'], result['paths'])
        self.assertEqual(len(result['required_roles']), 3)

    def test_B04_scope_event_identity_conflict(self):
        with isolated() as (_, _, c, t, f):
            s = Scope(c)
            s.add_events('delivery-1', [event(1, b='a.md')])
            self.error(24, s.add_events, 'delivery-1', [event(1, b='other.md')])
            self.assertEqual(c.execute('SELECT COUNT(*) FROM cumulative_changes').fetchone()[0], 1)

    def test_B05_incomplete_history_never_simplifies(self):
        for flags in ({'history_missing': True}, {'symlink': True}, {'submodule_unknown': True}):
            with self.subTest(flags=flags):
                result = summarize([event(1, b='x.md', **flags)], {'history_complete': True})
                self.assertTrue(result['incomplete'])
                self.assertEqual(len(result['required_roles']), 3)

    def test_B05_case_conflict_and_permutation_equivalence(self):
        events = [event(1, b='A.md'), event(2, b='a.md')]
        self.assertTrue(summarize(events, {'history_complete': True})['incomplete'])
        self.assertEqual(summarize(events, {'history_complete': True}),
                         summarize(events[::-1], {'history_complete': True}))

    def test_scope_persistent_snapshot_and_revision(self):
        with isolated() as (_, _, c, t, f):
            s = Scope(c)
            s.add_events('delivery-1', [event(1, b='a.md')])
            result = s.snapshot('delivery-1', (), CONTENT)
            body = loads(c.execute('SELECT manifest_json FROM fingerprints WHERE sha=?', (result.scope_sha,)).fetchone()[0])
            self.assertEqual(result.revision, 1)
            self.assertEqual(body['paths'], [['repo', 'a.md']])
            self.assertTrue(body['incomplete'])

    # ---------------------------------------------------------------- D / E
    def test_D02_bounded_busy_then_success(self):
        with isolated() as (path, _, c, t, f):
            other = sqlite3.connect(path / 'gate.db', autocommit=True)
            other.execute('BEGIN IMMEDIATE')
            c.execute('PRAGMA busy_timeout=1')
            try:
                self.error(23, Store(c).transact, Request('busy', digest('busy')), lambda con: {})
                self.assertFalse(c.in_transaction)
                self.assertEqual(t.conn.execute('SELECT COUNT(*) FROM sends').fetchone()[0], 0)
            finally:
                other.execute('ROLLBACK')
                other.close()
            self.assertEqual(Store(c).transact(Request('busy', digest('busy')), lambda con: {}).value, {})

    def test_D03_t1_faults_are_old_or_complete_new_state(self):
        for position in range(1, 12):
            with self.subTest(position=position):
                with isolated() as (_, _, c, t, f):
                    class Fault:
                        def __init__(self, conn):
                            self.conn, self.count = conn, 0

                        @property
                        def in_transaction(self):
                            return self.conn.in_transaction

                        def close(self):
                            self.conn.close()

                        def execute(self, sql, *args):
                            result = self.conn.execute(sql, *args)
                            if sql.startswith(('INSERT', 'UPDATE', 'COMMIT')):
                                self.count += 1
                                if self.count == position:
                                    raise sqlite3.OperationalError('injected I/O failure')
                            return result

                    e = Engine(c, t)
                    e.store = Store(Fault(c))
                    try:
                        e.prepare(DispatchRequest('fault', f, 0))
                    except GateError as exc:
                        self.assertEqual(exc.code, 26)
                    count = c.execute('SELECT COUNT(*) FROM action').fetchone()[0]
                    self.assertIn(count, (0, 1))
                    self.assertEqual(c.execute('SELECT COUNT(*) FROM consumed_nonce').fetchone()[0], count)
                    self.assertEqual(c.execute('SELECT COUNT(*) FROM reservations').fetchone()[0], 2 * count)
                    self.assertEqual(t.conn.execute('SELECT COUNT(*) FROM sends').fetchone()[0], 0)

    def test_D04_t2_not_sent_is_unknown_and_never_granted_twice(self):
        with isolated() as (_, _, c, t, f):
            e = Engine(c, t)
            e.prepare(DispatchRequest('p', f, 0))
            e.claim(DispatchRequest('c', f, 0), 0)
            self.assertEqual(e.claim(DispatchRequest('again', f, 0), 1).state, 'IN_FLIGHT')
            e.record(t.lookup(f.action_id, f.request_sha), 1)
            self.assertEqual(e.action(f.action_id).state, 'UNKNOWN')
            self.assertEqual(c.execute('SELECT COUNT(*) FROM slot').fetchone()[0], 1)
            self.assertEqual(t.conn.execute('SELECT COUNT(*) FROM sends').fetchone()[0], 0)

    def test_D05_io_error_quarantines_preserves_existing_rows(self):
        with isolated() as (_, _, c, t, f):
            class DiskFull:
                in_transaction = False

                def execute(self, *args):
                    raise sqlite3.OperationalError('database or disk is full')

            self.error(26, Store(DiskFull()).transact, Request('full', digest('full')), lambda _: {})
            self.assertEqual(c.execute('SELECT COUNT(*) FROM project').fetchone()[0], 1)
            self.assertEqual(t.conn.execute('SELECT COUNT(*) FROM sends').fetchone()[0], 0)

    def test_D06_frozen_binding_cannot_be_retargeted(self):
        with isolated() as (_, _, c, t, f):
            c.execute("INSERT INTO binding VALUES('sid','work-1','idle','native-ref')")
            with self.assertRaises(sqlite3.IntegrityError):
                c.execute("UPDATE binding SET sid='replacement',state='busy' WHERE sid='sid'")
            with self.assertRaises(sqlite3.IntegrityError):
                c.execute("DELETE FROM binding WHERE sid='sid'")

    def test_D06_event_chain_corruption_is_quarantined(self):
        with isolated() as (_, _, c, t, f):
            e = Engine(c, t)
            e.prepare(DispatchRequest('p', f, 0))
            damaged = sqlite3.connect(':memory:', autocommit=True)
            damaged.row_factory = sqlite3.Row
            c.backup(damaged)
            damaged.execute('DROP TRIGGER keep_ledger_events_update')
            damaged.execute("UPDATE ledger_events SET sha=?", ('0' * 64,))
            self.error(26, _recover_checked, damaged, (ROOT / 'gate/schema.sql').read_text())
            damaged.close()

    def test_E01_shared_pool_two_connections_exactly_one_reserves_last_unit(self):
        with isolated() as (path, _, c, t, f):
            c.execute("UPDATE budget SET cap=1")
            wins = []
            failures = []
            barrier = threading.Barrier(2)

            def contender(i):
                connection = sqlite3.connect(path / 'gate.db', autocommit=True)
                connection.row_factory = sqlite3.Row
                connection.execute('PRAGMA busy_timeout=1000')
                barrier.wait()

                def step(db):
                    row = db.execute("UPDATE budget SET reserved=reserved+1 WHERE budget_id='shared-bucket' AND spent+reserved+1<=cap")
                    if row.rowcount != 1:
                        raise GateError(24, 'pool exhausted')
                    return {'winner': i}

                try:
                    wins.append(Store(connection).transact(Request('race' + str(i), digest(i)), step).value)
                except GateError as exc:
                    failures.append(exc.code)
                finally:
                    connection.close()

            threads = [threading.Thread(target=contender, args=(i,)) for i in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
            self.assertTrue(all(not thread.is_alive() for thread in threads))
            self.assertEqual(len(wins), 1)
            self.assertEqual(failures, [24])
            self.assertEqual(c.execute("SELECT reserved FROM budget WHERE budget_id='shared-bucket'").fetchone()[0], 1)

    def test_D01_sync_and_fk_wrong_readback(self):
        for pragma, value in (('main.synchronous', 1), ('foreign_keys', 0)):
            with self.subTest(pragma=pragma):
                with isolated() as (_, _, c, t, f):
                    class Wrong:
                        def execute(self, sql, *a):
                            if sql == 'PRAGMA ' + pragma:
                                return c.execute('SELECT ?', (value,))
                            return c.execute(sql, *a)

                    self.error(20, _configure, Wrong(), False)

    def test_D02_reader_blocks_commit_rolls_back_then_success(self):
        with isolated() as (path, _, c, t, f):
            reader = sqlite3.connect(path / 'gate.db', autocommit=True)
            reader.execute('BEGIN')
            reader.execute('SELECT * FROM project').fetchall()
            c.execute('PRAGMA busy_timeout=1')

            def step(db):
                db.execute("UPDATE budget SET cap=11 WHERE budget_id='shared-bucket'")
                return {}

            self.error(23, Store(c).transact, Request('blocked-commit', digest('commit')), step)
            self.assertFalse(c.in_transaction)
            self.assertEqual(c.execute("SELECT cap FROM budget WHERE budget_id='shared-bucket'").fetchone()[0], 10)
            reader.execute('ROLLBACK')
            reader.close()
            Store(c).transact(Request('blocked-commit', digest('commit')), step)
            self.assertEqual(c.execute("SELECT cap FROM budget WHERE budget_id='shared-bucket'").fetchone()[0], 11)

    def test_E02_false_green_rejected(self):
        self.error(5, verify_runner, {'raw_exit': 5}, ['a'])
        good = dict(raw_exit=0, finished=True, collected=1, collected_ids=['a'], executed=['a'],
                    passed=['a'], skipped=0, empty_assertions=False, bad_events=0, mutants=['m'], killed=['m'],
                    oracles={'a': ['assert']})
        self.assertTrue(verify_runner(good, ['a'], ['m'], {'a': ['assert']}))
        for changed in ({'collected': 0}, {'executed': ['b']}, {'skipped': 1},
                        {'empty_assertions': True}, {'killed': []}, {'finished': False}, {'bad_events': 1}):
            with self.subTest(changed=changed):
                self.error(25, verify_runner, dict(good, **changed), ['a'])

    def test_E03_gateway_preserves_connection_without_cleanup(self):
        for status in ('missing', 'expired', 'workspace_conflict', 'disconnected', 'workspace_unconfirmed'):
            with self.subTest(status=status):
                self.error(22, gateway_guard, status)

    def test_R1_multisets_mutations_and_oracles(self):
        good = dict(raw_exit=0, finished=True, collected=1, collected_ids=['a'], executed=['a'], passed=['a'],
                    skipped=0, empty_assertions=False, bad_events=0, mutants=['m'], killed=['m'], oracles={'a': ['assert']})
        self.assertTrue(verify_runner(good, ['a'], ['m'], {'a': ['assert']}))
        for change in ({'passed': ['a', 'a']}, {'collected_ids': ['a', 'a']}, {'mutants': [], 'killed': []},
                       {'oracles': {}}, {'killed': ['m', 'm']}):
            with self.subTest(change=change):
                self.error(25, verify_runner, dict(good, **change), ['a'], ['m'], {'a': ['assert']})

    # ---------------------------------------------------------------- CLI / native
    def test_cli_closed_json_and_six_commands_have_valid_output(self):
        for raw in ('{"a":1,"a":2}', '{"a":NaN}', '{}', '\ufeff{}'):
            with self.subTest(raw=raw):
                self.assertEqual(handle('report', raw)['code'], 10)
        req = dict(schema='orca-gate/v1', command='report', request_id='r', project_id='project-1',
                   kind='audit', subject_id='delivery-1', after_seq=0, limit=10)
        self.assertEqual(handle('report', canonical(req))['code'], 21)
        with isolated() as (_, profile, c, t, f):
            result = handle('report', canonical(req), Runtime(profile, t))
            self.assertEqual((result['code'], result['as_of_seq']), (0, 0))
            self.assertEqual(len(result['artifact_sha']), 64)

    def test_native_receipt_is_not_self_authenticating(self):
        raw = canonical(dict(dispatch_id='d', task_id='t', sid='s', role='tester', k='w', rev=0, input_v=CONTENT))
        self.error(21, OrcaNative().verify, raw, {})
        self.error(24, OrcaNative(lambda _: None).verify, raw, {})
        self.assertEqual(OrcaNative(lambda _: loads(raw)).verify(raw, {'role': 'tester'})['sid'], 's')

    def test_R5_cli_dispatch_unknown_usage_then_reconcile_late_bill(self):
        with isolated() as (_, profile, c, t, f):
            original = t.lookup
            t.lookup = lambda *a: replace(original(*a), usage_refs=())
            request = dict(schema='orca-gate/v1', command='dispatch', request_id='dispatch-late',
                           project_id='project-1', work_key=f.k, scope_sha=f.scope_sha, approval_id=f.approval_id,
                           kind=f.kind, logical_slot=f.logical_slot, operation_sha=digest('op'), expected_rev=0)
            runtime = Runtime(profile, t, operations={request['operation_sha']: f})
            self.error(22, runtime.execute, request)
            self.assertEqual(c.execute('SELECT state FROM action').fetchone()[0], 'CONFIRMED')
            self.assertEqual(c.execute('SELECT COUNT(*) FROM reservations WHERE actual IS NULL').fetchone()[0], 2)
            t.lookup = original
            reconcile = dict(schema='orca-gate/v1', command='reconcile', request_id='late-lookup',
                             project_id='project-1', mode='lookup', action_id=f.action_id)
            self.assertEqual(handle('reconcile', canonical(reconcile), runtime)['code'], 0)
            self.assertEqual(c.execute('SELECT COUNT(*) FROM reservations WHERE actual IS NULL').fetchone()[0], 0)

    # ---------------------------------------------------------------- sessions
    def test_session_initial_new_identity_two_quickfixes_then_third_refused(self):
        with isolated() as (_, _, c, t, f):
            registry = {}
            native = OrcaNative(lambda d: registry[d])
            sessions = Sessions(c, native)
            c.execute("INSERT INTO defect VALUES('project-1','root-1','bug',0,0)")

            def receipt(rev, sid='fresh'):
                body = dict(dispatch_id=sid + '-' + str(rev), task_id='task', sid=sid,
                            role='developer', k='work-1', rev=rev, input_v=CONTENT)
                registry[body['dispatch_id']] = body
                return canonical(body)

            self.assertEqual(sessions.bind(receipt(0, 'fresh'), 'work-1', 0).value['kind'], 'new')
            for index, rev in enumerate((1, 2)):
                confirmed_launch(c, t, index)
                c.execute("UPDATE binding SET state='idle' WHERE state='busy'")
                bound = sessions.bind(receipt(rev, 'fresh'), 'work-1', rev, 'bug')
                self.assertEqual(bound.value['kind'], 'quickfix')
                self.assertEqual(bound.value['defect_repairs'], index + 1)
            c.execute("UPDATE binding SET state='idle' WHERE state='busy'")
            self.error(24, sessions.bind, receipt(3, 'fresh'), 'work-1', 3, 'bug')
            self.assertEqual(c.execute('SELECT repairs,rev FROM work').fetchone()[:], (2, 3))
            self.assertEqual(c.execute('SELECT repairs,failures FROM defect').fetchone()[:], (2, 0))
            self.assertEqual(c.execute('SELECT COUNT(*) FROM attempt').fetchone()[0], 2)
            self.assertEqual([r[0] for r in c.execute('SELECT DISTINCT kind FROM attempt')], ['quickfix'])
            c.execute("UPDATE binding SET state='idle' WHERE state='busy'")
            result = sessions.bind(receipt(3, 'fresh-next'), 'work-1', 3)
            self.assertEqual((result.value['sid'], result.value['kind'], result.value['repairs']),
                             ('fresh-next', 'new', 2))
            self.assertEqual(c.execute("SELECT state FROM binding WHERE sid='fresh'").fetchone()[0], 'sealed')
            self.assertEqual(c.execute('SELECT repairs,rev FROM work').fetchone()[:], (2, 4))

    def test_F2_new_sid_quickfix_shares_defect_quota_and_attempt(self):
        with isolated() as (_, _, c, t, f):
            registry = {}
            sessions = Sessions(c, OrcaNative(lambda d: registry[d]))
            c.execute("INSERT INTO defect VALUES('project-1','root-1','bug',0,0)")

            def receipt(sid):
                body = dict(dispatch_id=sid, task_id='task', sid=sid, role='developer', k='work-1',
                            rev=int(sid[1:]), input_v=CONTENT)
                registry[sid] = body
                return canonical(body)

            self.assertEqual(sessions.bind(receipt('s0'), 'work-1', 0).value['kind'], 'new')
            for index, rev in enumerate((1, 2)):
                confirmed_launch(c, t, index)
                c.execute("UPDATE binding SET state='idle' WHERE state<>'sealed'")
                bound = sessions.bind(receipt('s%d' % (index + 1)), 'work-1', rev, 'bug')
                self.assertEqual(bound.value['kind'], 'quickfix')
                self.assertEqual(bound.value['repairs'], bound.value['defect_repairs'])
                self.assertEqual(bound.value['repairs'], index + 1)
                self.assertEqual(c.execute("SELECT state FROM binding WHERE sid='s%d'" % index).fetchone()[0], 'sealed')
            c.execute("UPDATE binding SET state='idle' WHERE state<>'sealed'")
            self.error(24, sessions.bind, receipt('s3'), 'work-1', 3, 'bug')
            self.assertEqual(c.execute('SELECT repairs,rev FROM work').fetchone()[:], (2, 3))
            self.assertEqual(c.execute('SELECT repairs,failures FROM defect').fetchone()[:], (2, 0))
            self.assertEqual([tuple(r) for r in c.execute('SELECT sid,kind FROM attempt ORDER BY sid')],
                             [('s1', 'quickfix'), ('s2', 'quickfix')])
            self.assertEqual(c.execute('SELECT COUNT(*) FROM binding').fetchone()[0], 3)

    def test_R4_busy_sid_cannot_be_replaced(self):
        with isolated() as (_, _, c, t, f):
            registry = {}
            sessions = Sessions(c, OrcaNative(lambda d: registry[d]))

            def raw(sid, rev):
                body = dict(dispatch_id=sid, task_id='t', sid=sid, role='developer', k=f.k, rev=rev, input_v=CONTENT)
                registry[sid] = body
                return canonical(body)

            sessions.bind(raw('one', 0), f.k, 0)
            self.error(21, sessions.bind, raw('two', 1), f.k, 1)
            self.assertEqual(c.execute('SELECT sid,state FROM binding').fetchone()[:], ('one', 'busy'))

    # ---------------------------------------------------------------- evidence
    def test_freeze_environment_changes_even_at_same_content(self):
        m = dict(schema='orca-gate/manifest/v1', form='files', source_version=None, files=[],
                 dependency_sha=CONTENT, fixture_sha=CONTENT, env_sha=CONTENT, scope_sha=SCOPE,
                 policy_sha=CONTENT, effective_args_sha=CONTENT, runner_sha=CONTENT)
        a = freeze(Manifest(canonical(m)), CONTENT, SCOPE)
        b = freeze(Manifest(canonical(m)), '9' * 64, SCOPE)
        self.assertNotEqual(a.sha, b.sha)

    def test_evidence_three_roles_idempotent_close_and_environment_rejection(self):
        with isolated() as (path, _, c, t, f):
            verifier, expected, envelopes, runners = evidence_fixture(c, t, path)
            self.assertEqual(verifier.check_close(expected, False).status, 'HOLD')
            for envelope in envelopes:
                self.assertEqual(verifier.verify_receipt(envelope, expected).verdict, 'PASS')
                self.assertEqual(verifier.verify_receipt(envelope, expected).verdict, 'PASS')
            self.assertEqual(c.execute('SELECT COUNT(*) FROM evidence').fetchone()[0], 3)
            self.assertEqual(verifier.check_close(expected, False).status, 'READY')
            self.error(21, verifier.verify_receipt, envelopes[0], replace(expected, env_sha='9' * 64))
            self.assertEqual(verifier.check_close(expected, True, close_approval(c, expected)).status, 'READY')
            self.assertEqual(verifier.check_close(expected, True, close_approval(c, expected)).status, 'READY')
            self.assertEqual(c.execute('SELECT COUNT(*) FROM close_record').fetchone()[0], 1)

    def test_runner_same_content_different_environment_cannot_be_relabelled(self):
        with isolated() as (path, _, c, t, f):
            verifier, expected, envelopes, runners = evidence_fixture(c, t, path)
            runners['tester']['env_sha'] = '9' * 64
            self.error(21, verifier.verify_receipt, envelopes[1], expected)

    def test_R2_gateway_end_to_end_retains_occupancy(self):
        for gateway in (None, 'workspace_conflict', 'expired'):
            with self.subTest(gateway=gateway):
                with isolated() as (path, _, c, t, f):
                    verifier, expected, envelopes, runners = evidence_fixture(c, t, path)
                    pending = replace(f, k='pending-work', action_id='pending-action', approval_id='pending-permit',
                                      nonce='pending-nonce', claim_key='pending-claim', scope_sha=expected.scope_sha,
                                      caps=tuple(replace(cap, ceiling=1) for cap in f.caps))
                    c.execute('INSERT INTO work VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                              (pending.k, 'project-1', 'item-42', 'pending-root', 'pending-task', 'pending-sub', 'test',
                               'developer', 'delivery-1', expected.scope_sha, expected.policy_sha, CONTENT, 0, 0, 0, 0, '[]'))
                    c.execute('INSERT INTO approvals VALUES(?,?,?,?,?,?,?,?,?,?)',
                              (pending.approval_id, 'owner', 'owner', 'fixture', 'project-1', expected.scope_sha,
                               expected.policy_sha, pending.request_sha, time.time_ns() // 1000000 + 60000, 'trusted-pending'))
                    Engine(c, t).prepare(DispatchRequest('pending-prepare', pending, 0))
                    budget_before = [tuple(x) for x in c.execute('SELECT spent,reserved FROM budget')]
                    slots_before = [tuple(x) for x in c.execute('SELECT * FROM slot')]
                    before = [tuple(x) for x in c.execute('SELECT * FROM binding')]
                    if gateway is None:
                        runners['tester'].pop('gateway')
                    else:
                        runners['tester']['gateway'] = gateway
                    self.error(22, verifier.verify_receipt, envelopes[1], expected)
                    self.assertEqual([tuple(x) for x in c.execute('SELECT * FROM binding')], before)
                    self.assertEqual(c.execute('SELECT COUNT(*) FROM evidence').fetchone()[0], 0)
                    self.assertEqual([tuple(x) for x in c.execute('SELECT spent,reserved FROM budget')], budget_before)
                    self.assertEqual([tuple(x) for x in c.execute('SELECT * FROM slot')], slots_before)
                    self.assertTrue(slots_before)

    def test_R5_late_usage_record_and_shared_overcap_dedup(self):
        with isolated() as (_, _, c, t, f):
            e = Engine(c, t)
            e.prepare(DispatchRequest('p', f, 0))
            grant = e.claim(DispatchRequest('c', f, 0), 0)
            obs = t.apply_on_target(f, grant)
            original = t.lookup
            t.lookup = lambda *a: replace(original(*a), usage_refs=())
            e.record(replace(obs, usage_refs=()), 1)
            self.assertEqual(c.execute('SELECT COUNT(*) FROM reservations WHERE actual IS NULL').fetchone()[0], 2)
            t.lookup = original
            e.record(obs, 2)
            self.assertEqual(c.execute('SELECT COUNT(*) FROM reservations WHERE actual IS NULL').fetchone()[0], 0)
        with isolated() as (_, _, c, t, f):
            e = Engine(c, t)
            e.prepare(DispatchRequest('p', f, 0))
            grant = e.claim(DispatchRequest('c', f, 0), 0)
            obs = t.apply_on_target(f, grant)
            usage = tuple(replace(u, actual=99) for u in obs.usage_refs)
            over = replace(obs, usage_refs=usage)
            t.lookup = lambda *a: over
            self.error(24, e.record, over, 1)
            rev = c.execute('SELECT rev FROM work').fetchone()[0]
            self.error(24, e.settle, f.action_id, usage)
            self.error(24, e.record, over, 2)
            self.assertEqual(c.execute('SELECT rev FROM work').fetchone()[0], rev)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM ledger_events WHERE event_type='OVER_CAP_DEBT'").fetchone()[0], 1)

    def test_R6_close_replay_revalidates_revocation_and_live_work(self):
        with isolated() as (path, _, c, t, f):
            verifier, expected, envelopes, runners = evidence_fixture(c, t, path)
            for env in envelopes:
                verifier.verify_receipt(env, expected)
            req = close_approval(c, expected)
            self.assertEqual(verifier.check_close(expected, True, req).status, 'READY')
            c.execute("INSERT INTO revocation VALUES('close-permit','revoke-close')")
            self.error(24, verifier.check_close, expected, True, req)
            self.assertEqual(c.execute('SELECT COUNT(*) FROM close_record').fetchone()[0], 1)

    def test_R6_approval_query_inside_write_transaction_and_expiry_replay(self):
        with isolated() as (path, _, c, t, f):
            verifier, expected, envelopes, runners = evidence_fixture(c, t, path)
            for env in envelopes:
                verifier.verify_receipt(env, expected)
            request = close_approval(c, expected)
            trace = []
            c.set_trace_callback(trace.append)
            self.assertEqual(verifier.check_close(expected, True, request).status, 'READY')
            c.set_trace_callback(None)
            begin = next(i for i, s in enumerate(trace) if s == 'BEGIN IMMEDIATE')
            lookup = next(i for i, s in enumerate(trace) if 'SELECT * FROM approvals' in s)
            write = next(i for i, s in enumerate(trace) if 'INSERT OR IGNORE INTO close_record' in s)
            commit = next(i for i, s in enumerate(trace) if s == 'COMMIT')
            self.assertLess(begin, lookup)
            self.assertLess(lookup, write)
            self.assertLess(write, commit)
            expired = dict(request, approval_id='expired-close')
            c.execute('INSERT INTO approvals VALUES(?,?,?,?,?,?,?,?,?,?)',
                      ('expired-close', 'owner', 'owner', 'fixture', expected.project, expected.scope_sha,
                       expected.policy_sha, digest(expired), time.time_ns() // 1000000 - 1, 'trusted-expired'))
            self.error(24, verifier.check_close, expected, True, expired)
            c.execute("UPDATE work SET held=1,rev=rev+1 WHERE k='fixture-tester'")
            self.error(24, verifier.check_close, expected, True, request)

    def test_F5_later_failure_and_same_time_conflict_forbid_ready(self):
        with isolated() as (path, _, c, t, f):
            verifier, expected, envelopes, runners = evidence_fixture(c, t, path)
            for envelope in envelopes:
                verifier.verify_receipt(envelope, expected)
            self.assertEqual(verifier.check_close(expected, False).status, 'READY')
            base = loads(envelopes[1].canonical_json)
            failing = dict(runners['tester'])
            failing['stamp'] = 'fail'
            fail_env = evidence_variant(envelopes[1], dict(run_id='run-tester-fail', verdict='FAIL',
                                                           finished_ms=base['finished_ms'] + 10),
                                        failing, 'tester-fail', runners)
            self.error(25, verifier.verify_receipt, fail_env, expected)
            self.assertEqual(c.execute("SELECT verdict,raw_exit FROM evidence WHERE run_id='run-tester-fail'").fetchone()[:],
                             ('FAIL', 0))
            self.assertGreaterEqual(c.execute("SELECT COUNT(*) FROM ledger_events WHERE event_type='EVIDENCE_REJECTED'").fetchone()[0], 1)
            self.assertEqual(verifier.check_close(expected, False).reasons, ('latest evidence failed',))
            passing = dict(runners['tester'])
            passing['stamp'] = 'pass'
            pass_env = evidence_variant(envelopes[1], dict(run_id='run-tester-tie', verdict='PASS',
                                                           finished_ms=base['finished_ms'] + 10),
                                        passing, 'tester-tie', runners)
            self.assertEqual(verifier.verify_receipt(pass_env, expected).verdict, 'PASS')
            self.assertEqual(verifier.check_close(expected, False).reasons, ('conflicting evidence at same time',))

    def test_F5_stale_attempt_head_forbids_ready(self):
        with isolated() as (path, _, c, t, f):
            verifier, expected, envelopes, runners = evidence_fixture(c, t, path)
            for envelope in envelopes:
                verifier.verify_receipt(envelope, expected)
            self.assertEqual(verifier.check_close(expected, False).status, 'READY')
            c.execute("UPDATE work SET rev=rev+1 WHERE k='fixture-tester'")
            self.assertEqual(verifier.check_close(expected, False).reasons, ('stale input head',))

    # ---------------------------------------------------------------- reporting
    def test_reporting_frontmatter_additional_keys_and_blind_handoff(self):
        K = dict(project_id='p', item_id='i', task_id='t', subtask_id='s', stage='test', role='tester',
                 scope_hash=SCOPE, policy_hash=CONTENT)
        front = dict(schema='orca-gate/report/v1', K=K, root_id='r', delivery_id='d', V=CONTENT,
                     env_sha=CONTENT, suite_sha=CONTENT, scope_sha=SCOPE, dispatch='dispatch',
                     native_task='native', session='sid', model='fixture', effort='medium', as_of_seq=0,
                     generated_ms=1, verdict='HOLD', guarantee='PATH_ONLY', test=None, evidence_refs=[], missing=['native unrun'])
        report = build_report(ReportSnapshot(canonical(front), 0)).decode()
        self.assertTrue(report.startswith('---\n'))
        self.assertEqual(report.count('## '), 4)
        self.error(10, build_report, ReportSnapshot(canonical(dict(front, illegal='injection')), 0))
        handoff = dict(schema='orca-gate/handoff/v1', K=K, V=CONTENT, parent=None, approved_scope_ref='approval',
                       remaining_budget=[], repair_count=0, fail_count=0, work_rev=0, as_of_seq=0, required_gates=[],
                       alerts=[], open_blocks=[],
                       verified_facts=[dict(claim='reviewer PASS', source='reviewer', digest=CONTENT)],
                       unknowns=[], next_action='independent test')
        text = build_handoff(WorkSnapshot(canonical(handoff), 0), 'tester').decode()
        self.assertNotIn('reviewer PASS', text)

    def test_db_report_snapshot_is_authoritative_and_unbound_stays_hold(self):
        with isolated() as (_, _, c, t, f):
            snapshot = read_report_snapshot(c, 'project-1', 'delivery-1', CONTENT)
            body = loads(snapshot.canonical_json)
            self.assertEqual(body['K']['role'], 'developer')
            self.assertEqual(body['verdict'], 'HOLD')
            self.assertEqual(body['session'], 'unbound')
            self.assertEqual(body['V'], CONTENT)
            self.assertIn(b'## ', build_report(snapshot))

    # ---------------------------------------------------------------- scope freeze
    def test_R3_new_event_invalidates_t1_and_t2_before_snapshot(self):
        with isolated() as (_, _, c, t, f):
            e = Engine(c, t)
            e.prepare(DispatchRequest('p', f, 0))
            Scope(c).add_events('delivery-1', [event(777, b='late.md')])
            self.error(24, e.claim, DispatchRequest('c', f, 0), 0)
            self.error(24, e.prepare, DispatchRequest('new', replace(f, action_id='other'), 0))
            self.assertEqual(t.conn.execute('SELECT COUNT(*) FROM sends').fetchone()[0], 0)

    def test_R3_new_release_registry_invalidates_old_approval(self):
        with isolated() as (_, _, c, t, f):
            c.execute("INSERT INTO scope SELECT 'release-1',project_id,'release',baseline_sha,head_sha,target_ref,epoch,revision,sealed,snapshot_sha FROM scope")
            c.execute("INSERT INTO release_registry VALUES('repo','target','release-1')")
            self.error(24, Engine(c, t).prepare, DispatchRequest('old', f, 0))

    def test_R3_release_event_invalidates_aggregate_vector(self):
        with isolated() as (_, _, c, t, f):
            c.execute("INSERT INTO scope SELECT 'release-1',project_id,'release',baseline_sha,head_sha,target_ref,epoch,revision,sealed,snapshot_sha FROM scope")
            c.execute("INSERT INTO release_registry VALUES('repo','target','release-1')")
            snapshot = Scope(c).snapshot('delivery-1', (), CONTENT)
            assert_current_freeze(c, 'delivery-1', snapshot.scope_sha)
            Scope(c).add_events('release-1', [event(778, b='release.md')])
            self.error(24, assert_current_freeze, c, 'delivery-1', snapshot.scope_sha)

    def test_3A_new_association_invalidates_frozen_scope(self):
        with isolated() as (_, _, c, t, f):
            c.execute("INSERT INTO scope SELECT 'delivery-2',project_id,'delivery',baseline_sha,head_sha,target_ref,epoch,revision,sealed,snapshot_sha FROM scope")
            Scope(c).add_events('delivery-2', [event(901, b='existing.py')])
            snap = Scope(c).snapshot('delivery-1', (), CONTENT)
            assert_current_freeze(c, 'delivery-1', snap.scope_sha)
            c.execute("INSERT INTO scope_member VALUES('delivery-1','scope','delivery-2')")
            self.error(24, assert_current_freeze, c, 'delivery-1', snap.scope_sha)

    def test_3A_incomplete_freeze_never_grants(self):
        for phase in ('prepare', 'claim'):
            with self.subTest(phase=phase):
                with isolated() as (_, _, c, t, f):
                    e = Engine(c, t)
                    grants_before = dict(_GRANTS)
                    sha = digest({'incomplete': True})
                    c.execute("INSERT INTO fingerprints VALUES(?,'scope',?)", (sha, canonical({'incomplete': True})))
                    c.execute('UPDATE scope SET snapshot_sha=?', (sha,))
                    changed = replace(f, scope_sha=sha)
                    if phase == 'prepare':
                        self.error(21, e.prepare, DispatchRequest('incomplete', changed, 0))
                        self.assertEqual(c.execute('SELECT COUNT(*) FROM action').fetchone()[0], 0)
                    else:
                        from dataclasses import asdict
                        c.execute('INSERT INTO action VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                                  (changed.action_id, changed.k, changed.kind, changed.logical_slot, changed.claim_key,
                                   changed.request_sha, canonical(asdict(changed)), changed.approval_id,
                                   changed.expected_version, sha, 'PREPARED', 0, None))
                        self.error(21, e.claim, DispatchRequest('incomplete', changed, 0), 0)
                        self.assertEqual(c.execute('SELECT state FROM action').fetchone()[0], 'PREPARED')
                    self.assertEqual(_GRANTS, grants_before)
                    self.assertEqual(t.conn.execute('SELECT COUNT(*) FROM sends').fetchone()[0], 0)

    def test_3A_role_obligations_never_downgrade(self):
        with isolated() as (_, _, c, t, f):
            for logic in (True, False):
                with self.subTest(logic=logic):
                    body = dict(history_complete=True, logic=logic)
                    sha = digest(body)
                    c.execute("INSERT INTO fingerprints VALUES(?,'content',?)", (sha, canonical(body)))
                    snap = Scope(c).snapshot('delivery-1', (), sha)
                    frozen_body = loads(c.execute('SELECT manifest_json FROM fingerprints WHERE sha=?',
                                                  (snap.scope_sha,)).fetchone()[0])
                    self.assertEqual(frozen_body['required_roles'], ['developer', 'tester', 'reviewer'])
                    self.assertFalse(frozen_body['incomplete'])

    # ---------------------------------------------------------------- renames / behavior
    def test_F1_rename_forces_three_roles_and_verified_tree(self):
        rename_event = dict(event_id='rename', repo_id='repo', source_ref='git:rename', a_path='a.md',
                            b_path='b.md', adds=0, deletes=0, flags={'rename': True})
        verified = summarize([rename_event], tree('b.md'))
        self.assertEqual(verified['paths'], [['repo', 'a.md'], ['repo', 'b.md']])
        self.assertTrue(verified['renamed'] and verified['tree_verified'])
        self.assertEqual(verified['required_roles'], ['developer', 'tester', 'reviewer'])
        for candidate in ({'history_complete': True, 'logic': False}, tree('b.md', repo='other')):
            result = summarize([rename_event], candidate)
            self.assertFalse(result['tree_verified'])
            self.assertEqual(result['required_roles'], ['developer', 'tester', 'reviewer'])
        docs = summarize([dict(event_id='doc', repo_id='repo', source_ref='git:doc', a_path=None,
                               b_path='note.md', adds=0, deletes=0, flags={})], tree('note.md'))
        self.assertTrue(docs['tree_verified'])
        self.assertEqual(docs['required_roles'], ['developer', 'reviewer'])

    def test_F5_verify_behavior_rejects_misaligned_nodes_and_oracles(self):
        mutation = dict(mutants=['M1'], killed=['M1'],
                        oracle_checks={'M1': [dict(oracle='required_roles_three', baseline='PASS', mutant='FAIL',
                            location=dict(file='gate/scope.py', anchor_line=92, anchor_expression='len(touched) > 3',
                                          mutant_expression='len(touched) > 4', mutation_sha='a' * 64,
                                          mutant_line=92, oracle_line=5))]})
        base = dict(executed=['n1'], failed=[], skipped=0, xfailed=[], xpassed=[], errors=[], bad_events=0,
                    behavior_results={'B-01': dict(status='PASS', nodes=['n1'],
                        checks={'n1': [dict(line=2, kind='assert', source='required_roles == three')]},
                        oracles={'required_roles_three': dict(node='n1', line=2, kind='assert')})},
                    mutation_results=mutation)
        frozen_map = dict(case_nodes={'B-01': ['n1']}, case_oracles={'B-01': ['required_roles_three']},
                          mutant_map={'M1': {'oracle': 'required_roles_three'}}, mutation_sha={'M1': 'a' * 64})
        self.assertTrue(verify_behavior(base, ['B-01'], ['M1'], frozen_map))
        self.error(25, verify_behavior, {**base, 'executed': ['n2']}, ['B-01'], ['M1'], frozen_map)
        self.error(25, verify_behavior, base, ['B-01'], ['M1'], {**frozen_map, 'case_nodes': {'B-01': ['n2']}})
        empty = {**base, 'behavior_results': {'B-01': dict(status='PASS', nodes=['n1'], checks={'n1': []},
                                                           oracles={'required_roles_three': dict(node='n1', line=2)})}}
        self.error(25, verify_behavior, empty, ['B-01'], ['M1'], frozen_map)
        self.error(25, verify_behavior, {**base, 'xpassed': ['n1']}, ['B-01'], ['M1'], frozen_map)
        self.error(25, verify_behavior, base, ['B-01'], ['M1'], {**frozen_map, 'mutant_map': {'M1': {'oracle': 'other'}}})
        self.error(25, verify_behavior, base, ['B-01'], ['M1'], {**frozen_map, 'mutation_sha': {'M1': 'b' * 64}})
        misplaced = {'M1': {'file': 'gate/scope.py', 'anchor_line': 1, 'anchor_expression': 'x', 'mutant_expression': 'y'}}
        self.error(25, verify_behavior, base, ['B-01'], ['M1'], {**frozen_map, 'anchors': misplaced})


if __name__ == '__main__':
    unittest.main()