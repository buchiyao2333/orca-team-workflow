import concurrent.futures
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import usage


class UsageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        (self.root / 'projects').mkdir()
        self.p = self.root / 'projects' / 'synthetic'
        self.p.mkdir()
        self.patch = patch.object(usage, 'ROOT', self.root)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def row(self, dispatch='ctx_a', **kw):
        return dict(task_id='task_a', dispatch_id=dispatch, **kw)

    def rows(self):
        return usage.ledger(self.p)[1]

    def test_overlap_duplicate_completion(self):
        a = self.row(started_at='2026-12-22 07:00:00', completed_at='2026-12-22T07:10:00Z')
        usage.record(self.p, a)
        usage.record(self.p, a)
        usage.record(self.p, self.row('ctx_b', started_at='2026-12-22T07:05:00Z'))
        usage.record(self.p, self.row('ctx_b', completed_at='2026-12-22T07:15:00Z'))
        s = usage.summarize(self.rows())
        self.assertEqual((s['dispatches'], s['wall_span_seconds'], s['known_worker_seconds']), (2, 900, 1200))

    def test_followup_is_not_retry_and_correction(self):
        usage.record(self.p, self.row('ctx_b', follow_up_of='ctx_a'))
        self.assertEqual(usage.summarize(self.rows())['explicit_retries'], 0)
        usage.record(self.p, self.row('ctx_b', retry_of='ctx_a'), True)
        usage.record(self.p, self.row('ctx_b', retry_of='ctx_c'), True)
        self.assertEqual(self.rows()[0]['retry_of'], 'ctx_c')
        before = (self.p / 'dispatch_usage.json').read_bytes()
        with self.assertRaises(ValueError):
            usage.record(self.p, self.row('ctx_c', retry_of='ctx_b'))
        self.assertEqual(before, (self.p / 'dispatch_usage.json').read_bytes())

    def test_unknown_and_partial_by_model(self):
        usage.record(self.p, self.row(model='vendor/model[1m]', input_tokens=0))
        usage.record(self.p, self.row('ctx_b', model='vendor/model[1m]', input_tokens=10, output_tokens=3))
        usage.record(self.p, self.row('ctx_c'))
        s = usage.summarize(self.rows())
        self.assertIsNone(s['wall_span_seconds'])
        self.assertIsNone(s['known_worker_seconds'])
        self.assertEqual(s['by_model']['vendor/model[1m]']['input_tokens_coverage'], '2/2')
        self.assertEqual(s['by_model']['vendor/model[1m]']['output_tokens_coverage'], '1/2')
        self.assertIsNone(s['by_model']['unknown']['input_tokens_known_sum'])

    def test_receipt_exact_and_privacy(self):
        payload = {'result': {'dispatch': {'id': 'ctx_a', 'task_id': 'task_a', 'status': 'failed', 'conversation': 'SECRET', 'credential': 'SECRET'}}}
        usage.record(self.p, usage.extract(payload, 'task_a', 'ctx_a'))
        self.assertNotIn('SECRET', (self.p / 'dispatch_usage.json').read_text())
        with self.assertRaises(ValueError):
            usage.extract(payload, 'task_other', 'ctx_a')
        with self.assertRaises(ValueError):
            usage.extract(payload, 'task_a', 'ctx_other')

    def test_conflict_bad_values_preserve(self):
        usage.record(self.p, self.row(input_tokens=5))
        before = (self.p / 'dispatch_usage.json').read_bytes()
        for kw in [dict(input_tokens=6), dict(input_tokens=-1), dict(input_tokens=True), dict(started_at='bad'), dict(started_at='2026-12-23', completed_at='2026-12-22')]:
            with self.assertRaises(ValueError):
                usage.record(self.p, self.row(**kw))
            self.assertEqual(before, (self.p / 'dispatch_usage.json').read_bytes())

    def test_paths_and_lock(self):
        for p in [self.root, self.p / 'missing', Path('relative')]:
            with self.assertRaises((ValueError, OSError)):
                usage.record(p, self.row())
        (self.p / '.dispatch_usage.lock').touch()
        with self.assertRaises(FileExistsError):
            usage.record(self.p, self.row())
        self.assertFalse((self.p / 'dispatch_usage.json').exists())

    def test_atomic_failure(self):
        usage.record(self.p, self.row())
        before = (self.p / 'dispatch_usage.json').read_bytes()
        with patch.object(usage.os, 'replace', side_effect=OSError('synthetic')):
            with self.assertRaises(OSError):
                usage.record(self.p, self.row('ctx_b'))
        self.assertEqual(before, (self.p / 'dispatch_usage.json').read_bytes())
        self.assertEqual(list(self.p.glob('.dispatch_usage.*')), [])

    def test_concurrent_no_lost_update(self):
        def write(i):
            try:
                usage.record(self.p, self.row('ctx_' + str(i)))
                return True
            except FileExistsError:
                return False
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            successes = sum(pool.map(write, range(24)))
        self.assertEqual(len(self.rows()), successes)

    def test_corrupt_ledger_and_task_mismatch(self):
        usage.record(self.p, self.row())
        with self.assertRaises(ValueError):
            usage.record(self.p, dict(task_id='task_other', dispatch_id='ctx_a'))
        path = self.p / 'dispatch_usage.json'
        path.write_text('{broken', encoding='utf-8')
        with self.assertRaises(ValueError):
            usage.record(self.p, self.row())
        self.assertEqual(path.read_text(), '{broken')

    def test_public_allowlist_contract(self):
        self.assertEqual(set(usage.clean(self.row())), set(usage.FIELDS))
        self.assertEqual(len(usage.FIELDS), 10)
        self.assertNotIn('conversation', usage.FIELDS)

    def test_synthetic_contract_omissions(self):
        for field in ('task_id', 'dispatch_id'):
            row = self.row()
            del row[field]
            with self.subTest(field=field), self.assertRaises(ValueError):
                usage.clean(row)

    def test_default_cli_never_calls_external(self):
        with patch.object(usage.subprocess, 'run', side_effect=AssertionError('external')) as call:
            for command in ('record', 'summary'):
                args = ['usage.py', command, '--project', str(self.p),
                        '--task', 'task_a', '--dispatch', 'ctx_a']
                with patch.object(sys, 'argv', args), contextlib.redirect_stdout(io.StringIO()):
                    usage.main()
            call.assert_not_called()

    def test_fetch_wrong_dispatch_or_task_preserves_ledger(self):
        usage.record(self.p, self.row())
        before = (self.p / 'dispatch_usage.json').read_bytes()
        for task, dispatch in [('other_task', 'ctx_a'), ('task_a', 'other_dispatch')]:
            payload = {'result': {'dispatch': {'id': dispatch, 'task_id': task}}}
            response = subprocess.CompletedProcess([], 0, json.dumps(payload), '')
            args = ['usage.py', 'record', '--project', str(self.p), '--task',
                    'task_a', '--dispatch', 'ctx_a', '--fetch']
            with patch.object(sys, 'argv', args), patch.object(
                    usage.subprocess, 'run', return_value=response), contextlib.redirect_stderr(
                    io.StringIO()), self.assertRaises(SystemExit) as error:
                usage.main()
            self.assertEqual(error.exception.code, 1)
            self.assertEqual(before, (self.p / 'dispatch_usage.json').read_bytes())

    def test_missing_tokens_are_unknown_not_zero(self):
        summary = usage.summarize([usage.clean(self.row())])
        group = summary['by_model']['unknown']
        self.assertIsNone(group['input_tokens_known_sum'])
        self.assertIsNone(group['output_tokens_known_sum'])
        self.assertEqual(group['input_tokens_coverage'], '0/1')

    def time_cli(self, dispatch, field, value, fetch=False):
        args = ['usage.py', 'record', '--project', str(self.p), '--task',
                'task_a', '--dispatch', dispatch, '--' + field.replace('_', '-'), value]
        if fetch:
            args.append('--fetch')
        with patch.object(sys, 'argv', args), contextlib.redirect_stdout(io.StringIO()):
            usage.main()

    def test_fetch_equivalent_times_and_repeat_completion(self):
        canonical = '2026-12-22T07:00:00+00:00'
        variants = ('2026-12-22T07:00:00Z', '2026-12-22 07:00:00',
                    '2026-12-22T09:00:00+02:00', '2026-12-22T02:00:00-05:00')
        for field, receipt_field in [('started_at', 'dispatched_at'),
                                     ('completed_at', 'completed_at')]:
            for index, value in enumerate(variants):
                dispatch = field + str(index)
                payload = {'result': {'dispatch': dict(
                    id=dispatch, task_id='task_a', **{receipt_field: canonical})}}
                response = subprocess.CompletedProcess([], 0, json.dumps(payload), '')
                self.assertEqual(usage.timestamp(value), canonical)
                # Initially incomplete, then fetched completion and repeated equivalents.
                usage.record(self.p, self.row(dispatch))
                with patch.object(usage.subprocess, 'run', return_value=response):
                    self.time_cli(dispatch, field, value, fetch=True)
                    self.time_cli(dispatch, field, canonical, fetch=True)
                self.time_cli(dispatch, field, value)
                row = next(r for r in self.rows() if r['dispatch_id'] == dispatch)
                self.assertEqual(row[field], canonical)

    def test_time_conflicts_and_invalid_inputs_preserve_ledger(self):
        canonical = '2026-12-22T07:00:00+00:00'
        for field, receipt_field in [('started_at', 'dispatched_at'),
                                     ('completed_at', 'completed_at')]:
            dispatch = field
            usage.record(self.p, self.row(dispatch, **{field: canonical}))
            before = (self.p / 'dispatch_usage.json').read_bytes()
            payload = {'result': {'dispatch': dict(
                id=dispatch, task_id='task_a', **{receipt_field: canonical})}}
            response = subprocess.CompletedProcess([], 0, json.dumps(payload), '')
            for fetch in (False, True):
                for value in ('2026-12-22T07:00:01Z', 'invalid-date'):
                    with self.subTest(field=field, fetch=fetch, value=value), patch.object(
                            usage.subprocess, 'run', return_value=response), contextlib.redirect_stderr(
                            io.StringIO()), self.assertRaises(SystemExit) as error:
                        self.time_cli(dispatch, field, value, fetch)
                    self.assertEqual(error.exception.code, 1)
                    self.assertEqual(before, (self.p / 'dispatch_usage.json').read_bytes())

    def test_cli_runtime_fetch_and_private_error(self):
        payload = {'result': {'dispatch': {'id': 'ctx_a', 'task_id': 'task_a', 'status': 'failed', 'secret': str('NEVER_ECHO')}}}
        response = subprocess.CompletedProcess([], 0, json.dumps(payload), '')
        args = ['usage.py', 'record', '--project', str(self.p), '--task', 'task_a', '--dispatch', 'ctx_a', '--fetch', '--runtime-stdin']
        runtime = json.dumps({'worker_done': {'runtime': {'model': 'actual/model', 'input_tokens': 12, 'conversation': 'NEVER_ECHO'}}})
        output = io.StringIO()
        with patch.object(sys, 'argv', args), patch.object(sys, 'stdin', io.StringIO(runtime)), patch.object(usage.subprocess, 'run', return_value=response) as run, contextlib.redirect_stdout(output):
            usage.main()
        self.assertEqual(run.call_args.args[0], ['orca', 'orchestration', 'dispatch-show', '--task', 'task_a', '--json'])
        self.assertEqual(output.getvalue(), 'recorded\n')
        self.assertEqual(self.rows()[0]['model'], 'actual/model')
        self.assertNotIn('NEVER_ECHO', (self.p / 'dispatch_usage.json').read_text())
        response.stdout = 'NEVER_ECHO malformed json'
        error = io.StringIO()
        with patch.object(sys, 'argv', args[:-1]), patch.object(usage.subprocess, 'run', return_value=response), contextlib.redirect_stderr(error), self.assertRaises(SystemExit):
            usage.main()
        self.assertNotIn('NEVER_ECHO', error.getvalue())


if __name__ == '__main__':
    unittest.main()
