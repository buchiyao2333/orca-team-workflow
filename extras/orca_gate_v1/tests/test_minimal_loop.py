"""Step 3.0 local-only process crash oracle; no production target is contacted.

This module is also imported by the other offline tests for ``isolated`` and
the frozen request fixtures.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import bootstrap  # noqa: F401  (inserts the runtime package on sys.path)

from gate import bootstrap as gate_bootstrap
from gate.bootstrap import open_checked
from gate.fixture_target import FixtureTarget
from gate.transitions import Engine
from gate.types import (ApprovedProfile, BudgetCap, DispatchRequest, FrozenRequest,
                        GateError, SendGrant, ActionRecord, canonical)

SCOPE = '1' * 64
POLICY = '2' * 64
CONTENT = '3' * 64


def frozen():
    return FrozenRequest('action-1', 'work-1', 'protected_write', 'logical-1', 'claim-1', 'approval-1',
                         '0', SCOPE, POLICY, CONTENT, 'nonce-1', 'owner', 'owner', 'fixture',
                         canonical({'value': 'one target effect'}),
                         (BudgetCap('project-bucket', 'tokens', 'period-1', 8),
                          BudgetCap('shared-bucket', 'tokens', 'period-1', 5)), 'resource-1')


def seed(conn, f):
    # Trusted fixture control plane. No runtime API mints approvals from caller claims.
    conn.execute('BEGIN IMMEDIATE')
    try:
        conn.execute('INSERT INTO project VALUES(?,?)', ('project-1', '4' * 64))
        for sha, kind in ((SCOPE, 'scope'), (POLICY, 'policy'), (CONTENT, 'content')):
            conn.execute('INSERT INTO fingerprints VALUES(?,?,?)',
                         (sha, kind, canonical({'incomplete': False}) if kind == 'scope' else '{}'))
        conn.execute('INSERT INTO scope VALUES(?,?,?,?,?,?,?,?,?,?)',
                     ('delivery-1', 'project-1', 'delivery', CONTENT, CONTENT, 'fixture', 0, 0, 0, SCOPE))
        conn.execute('INSERT INTO work VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                     ('work-1', 'project-1', 'item-42', 'root-1', 'task-1', 'subtask-1', 'Step3.0',
                      'developer', 'delivery-1', SCOPE, POLICY, CONTENT, 0, 0, 0, 0, '[]'))
        conn.execute('INSERT INTO approvals VALUES(?,?,?,?,?,?,?,?,?,?)',
                     ('approval-1', 'owner', 'owner', 'fixture', 'project-1', SCOPE, POLICY,
                      f.request_sha, time.time_ns() // 1000000 + 3600000, 'trusted-fixture:approval-1'))
        for cap in f.caps:
            conn.execute('INSERT INTO budget VALUES(?,?,?,?,?,?)', (cap.bucket, cap.unit, cap.period, 10, 0, 0))
        conn.execute('COMMIT')
    except BaseException:
        conn.execute('ROLLBACK')
        raise


@contextmanager
def isolated():
    with tempfile.TemporaryDirectory(dir=tempfile.gettempdir()) as work:
        path = Path(work)
        f = frozen()
        profile = ApprovedProfile(path / 'gate.db', 'fixture-db-1', initialize=True)
        conn = open_checked(profile, False)
        target = FixtureTarget(path / 'target.db')
        seed(conn, f)
        try:
            yield path, profile, conn, target, f
        finally:
            conn.close()
            target.close()


def child(mode, work):
    path = Path(work)
    conn = open_checked(ApprovedProfile(path / 'gate.db', 'fixture-db-1'), False)
    target = FixtureTarget(path / 'target.db', hide_lookup=mode == 'restart')
    engine = Engine(conn, target)
    f = frozen()
    try:
        if mode == 'crash':
            grant = engine.claim(DispatchRequest('claim-request', f, 0), 0)
            assert isinstance(grant, SendGrant)
            target.apply_on_target(f, grant, crash_after_write=True)
            raise AssertionError('crash injection did not exit')
        assert mode == 'restart'
        # Neither exact replay nor a new transport request may reconstruct SendGrant.
        exact = engine.claim(DispatchRequest('claim-request', f, 0), 0)
        new = engine.claim(DispatchRequest('replay-request:' + str(exact.rev), f, 0), exact.rev)
        assert isinstance(exact, ActionRecord) and isinstance(new, ActionRecord)
        obs = target.lookup(f.action_id, f.request_sha)
        assert obs.finality == 'UNKNOWN'
        current = engine.record(obs, new.rev)
        assert current.state == 'UNKNOWN'
        assert conn.execute('SELECT COUNT(*) FROM slot').fetchone()[0] == 1
        assert [tuple(r) for r in conn.execute('SELECT spent,reserved FROM budget ORDER BY budget_id')] == [(0, 8), (0, 5)]
        assert conn.execute("SELECT COUNT(*) FROM ledger_events WHERE event_type='CLAIMED'").fetchone()[0] == 1
        print(canonical({'state': current.state, 'rev': current.rev, 'grant': False, 'reserved': [8, 5]}))
    finally:
        conn.close()
        target.close()


def run_child(mode, path):
    code = ("import runpy; runpy.run_path(" + repr(str(Path(__file__).resolve())) +
            ")[\"child\"](" + repr(mode) + ',' + repr(str(path)) + ')')
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
    tests_dir = str(Path(__file__).resolve().parent)
    env['PYTHONPATH'] = tests_dir + os.pathsep + env.get('PYTHONPATH', '')
    return subprocess.run([sys.executable, '-B', '-c', code], capture_output=True, text=True,
                          env=env, timeout=60)


class MinimalLoopTests(unittest.TestCase):
    def error(self, code, function, *args, **kwargs):
        with self.assertRaises(GateError) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)

    def test_minimal_loop_lost_receipt_two_process_restarts_idempotent_settlement(self):
        with isolated() as (path, profile, conn, target, f):
            self.assertEqual(conn.execute('PRAGMA journal_mode').fetchone()[0], 'delete')
            self.assertEqual(conn.execute('PRAGMA synchronous').fetchone()[0], 3)
            self.assertEqual(conn.execute('PRAGMA foreign_keys').fetchone()[0], 1)
            self.assertEqual(conn.execute('PRAGMA busy_timeout').fetchone()[0], 5000)
            engine = Engine(conn, target)
            initial = engine.prepare(DispatchRequest('prepare-request', f, 0))
            self.assertEqual((initial.state, initial.rev), ('PREPARED', 0))
            # Reserve and nonce consumption happen in T1, before any send can occur.
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM consumed_nonce').fetchone()[0], 1)
            self.assertEqual([tuple(r) for r in conn.execute('SELECT spent,reserved FROM budget ORDER BY budget_id')],
                             [(0, 8), (0, 5)])
            self.assertEqual(target.conn.execute('SELECT COUNT(*) FROM sends').fetchone()[0], 0)
            conn.close()
            crash = run_child('crash', path)
            self.assertEqual(crash.returncode, 91, (crash.stdout, crash.stderr))
            # Two genuine fresh OS processes, each with no surviving grant/token registry.
            for _ in range(2):
                restart = run_child('restart', path)
                self.assertEqual(restart.returncode, 0, (restart.stdout, restart.stderr))
                self.assertEqual(json.loads(restart.stdout)['state'], 'UNKNOWN')
            conn = open_checked(replace(profile, initialize=False), False)
            try:
                engine = Engine(conn, target)
                obs = target.lookup(f.action_id, f.request_sha)
                self.assertEqual(obs.finality, 'CONFIRMED')
                confirmed = engine.record(obs, engine.action(f.action_id).rev)
                self.assertEqual(confirmed.state, 'CONFIRMED')
                self.assertEqual(engine.record(obs, confirmed.rev), confirmed)
                # T3 atomically applied the authority's available usage; explicit settlement replays are no-ops.
                first = engine.settle(f.action_id, obs.usage_refs)
                self.assertTrue(first.settled)
                self.assertEqual(engine.settle(f.action_id, obs.usage_refs), first)
                self.assertEqual(target.conn.execute('SELECT COUNT(*) FROM sends').fetchone()[0], 1)
                self.assertEqual(target.conn.execute('SELECT SUM(effect_count) FROM effects').fetchone()[0], 1)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM ledger_events WHERE event_type='TERMINAL'").fetchone()[0], 1)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM ledger_events WHERE event_type='SETTLED'").fetchone()[0], 1)
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM slot').fetchone()[0], 0)
                self.assertEqual([tuple(r) for r in conn.execute('SELECT spent,reserved FROM budget ORDER BY budget_id')],
                                 [(3, 0), (3, 0)])
                self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(), [])
                self.assertEqual(conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
                # Read-only connections use the same guards and cannot mutate the ledger.
                ro = open_checked(replace(profile, initialize=False), True)
                try:
                    with self.assertRaises(sqlite3.OperationalError):
                        ro.execute("INSERT INTO project VALUES('forbidden','x')")
                finally:
                    ro.close()
            finally:
                conn.close()

    def test_wal_readback_rejected_with_exit_20(self):
        with isolated() as (_, profile, conn, target, f):
            real_connect = gate_bootstrap._connect
            writes = []

            class FalseWal:
                def __init__(self, inner):
                    self.inner = inner

                def execute(self, sql, *args):
                    if sql == 'PRAGMA main.journal_mode':
                        return self.inner.execute("SELECT 'wal'")
                    writes.append(sql)
                    return self.inner.execute(sql, *args)

                def close(self):
                    self.inner.close()

                def __setattr__(self, name, value):
                    if name == 'inner':
                        object.__setattr__(self, name, value)
                    else:
                        setattr(self.inner, name, value)

            with mock.patch.object(gate_bootstrap, '_connect', lambda *a: FalseWal(real_connect(*a))):
                with self.assertRaises(GateError) as error:
                    open_checked(replace(profile, initialize=False), False)
            self.assertEqual(error.exception.exit_code, 20)
            self.assertEqual(writes, [])  # Guard rejected WAL before any attempted conversion/business DML.

    def test_t1_reserve_failure_rolls_back_nonce_action_and_every_bucket(self):
        with isolated() as (_, profile, conn, target, f):
            conn.execute("UPDATE budget SET cap=4 WHERE budget_id='shared-bucket'")
            engine = Engine(conn, target)
            with self.assertRaises(GateError) as error:
                engine.prepare(DispatchRequest('prepare-request', f, 0))
            self.assertEqual(error.exception.code, 24)
            for table in ('action', 'consumed_nonce', 'reservations', 'slot', 'requests', 'ledger_events'):
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0], 0)
            self.assertTrue(all(tuple(r) == (0, 0) for r in conn.execute('SELECT spent,reserved FROM budget')))
            self.assertEqual(target.conn.execute('SELECT COUNT(*) FROM sends').fetchone()[0], 0)

    def test_grant_one_use_and_unknown_cannot_release_or_forge_evidence(self):
        with isolated() as (_, profile, conn, target, f):
            engine = Engine(conn, target)
            engine.prepare(DispatchRequest('prepare', f, 0))
            grant = engine.claim(DispatchRequest('claim', f, 0), 0)
            self.assertIsInstance(grant, SendGrant)
            obs = target.apply_on_target(f, grant)
            with self.assertRaises(GateError):
                target.apply_on_target(f, grant)
            target.hide_lookup = True
            unknown = target.lookup(f.action_id, f.request_sha)
            engine.record(unknown, 1)
            with self.assertRaises(GateError) as err:
                engine.settle(f.action_id, obs.usage_refs)
            self.assertEqual(err.exception.code, 22)
            with self.assertRaises(GateError) as err:
                engine.record(obs, 2)
            self.assertEqual(err.exception.code, 24)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM reservations WHERE actual IS NULL').fetchone()[0], 2)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM slot').fetchone()[0], 1)
            self.assertEqual(target.conn.execute('SELECT COUNT(*) FROM sends').fetchone()[0], 1)

    def test_schema_contracts_ddl_counts_and_strict_tables(self):
        ddl = (bootstrap.RUNTIME_ROOT / 'gate/schema.sql').read_text(encoding='utf-8')
        self.assertEqual(ddl.count('CREATE TABLE '), 28)
        self.assertEqual(ddl.count('CREATE TRIGGER '), 47)
        with isolated() as (_, profile, conn, target, f):
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sqlite_schema WHERE type='table'").fetchone()[0], 28)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0], 47)
            self.assertTrue(all(r[5] == 1 for r in conn.execute('PRAGMA table_list')
                                if r[1] not in ('sqlite_schema', 'sqlite_temp_schema')))

    def test_revoked_approval_after_prepare_never_creates_grant(self):
        with isolated() as (_, profile, conn, target, f):
            engine = Engine(conn, target)
            engine.prepare(DispatchRequest('prepare', f, 0))
            conn.execute("INSERT INTO revocation VALUES('approval-1','trusted-fixture:revoked')")
            with self.assertRaises(GateError) as error:
                engine.claim(DispatchRequest('claim', f, 0), 0)
            self.assertEqual(error.exception.code, 24)
            self.assertEqual(engine.action(f.action_id).state, 'PREPARED')
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM slot').fetchone()[0], 1)
            self.assertEqual(target.conn.execute('SELECT COUNT(*) FROM sends').fetchone()[0], 0)


if __name__ == '__main__':
    unittest.main()