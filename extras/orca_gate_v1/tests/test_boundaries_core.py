"""Real process/disk boundary checks (launcher, loopback HTTP target, HWM).

All artifacts are confined to a temporary directory outside the runtime package.
No fixed port is touched and no network target is contacted.
"""
from contextlib import closing
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

import bootstrap

from gate import hwm, http_target

PYTHON = sys.executable
ROOT = bootstrap.RUNTIME_ROOT


def clean_env():
    env = {k: v for k, v in os.environ.items()
           if k.upper() in ('SYSTEMROOT', 'WINDIR', 'PATH', 'LOCALAPPDATA', 'TEMP', 'TMP', 'COMSPEC')}
    for key in ('PYTHONPATH', 'PYTHONHOME', 'TMPDIR'):
        env.pop(key, None)
    env['TEMP'] = env['TMP'] = tempfile.gettempdir()
    return env


def request(key='a', version=0, **extra):
    return dict(idempotency_key=key, expected_version=version, deadline_ts=time.time() + 30,
                payload={'value': 1}, **extra)


class LauncherTrustTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='boundary-core-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _build(self, root):
        base = [PYTHON, '-I', '-B', '-S', str(root / 'gate' / 'launcher.py')]
        return subprocess.run(base + ['--build', '--root', str(root)],
                              capture_output=True, text=True, env=clean_env())

    def test_trust_real_isolation_tamper_flags(self):
        for tampered in ('gate/types.py', 'gate/schema.sql'):
            with self.subTest(tampered=tampered):
                case = Path(tempfile.mkdtemp(prefix='boundary-tamper-', dir=str(self.tmp)))
                copy = case / 'copy'
                shutil.copytree(ROOT / 'gate', copy / 'gate', ignore=shutil.ignore_patterns('__pycache__'))
                shutil.copytree(ROOT / 'contracts', copy / 'contracts')
                built = self._build(copy)
                self.assertEqual(built.returncode, 0, built.stderr)
                anchor = case / 'anchor.json'
                anchor.write_text(built.stdout, encoding='utf-8')
                args = ['--verify', str(anchor), '--root', str(copy)]
                base = [PYTHON, '-I', '-B', '-S', str(copy / 'gate/launcher.py')]
                good = subprocess.run(base + args, capture_output=True, text=True, env=clean_env())
                self.assertEqual(good.returncode, 0, good.stderr)
                # Without -I -B -S the launcher refuses to trust anything.
                self.assertEqual(subprocess.run([PYTHON, str(copy / 'gate/launcher.py')] + args,
                                                capture_output=True, env=clean_env()).returncode, 20)
                with (copy / tampered).open('ab') as stream:
                    stream.write(b'\n# offline tamper\n')
                self.assertEqual(subprocess.run(base + args, capture_output=True, env=clean_env()).returncode, 20)

    def test_trust_override_and_module_manifest(self):
        # The public runtime root is tested in place with the isolated launcher.
        base = [PYTHON, '-I', '-B', '-S', str(ROOT / 'gate/launcher.py')]
        result = subprocess.run(base + ['--build', '--root', str(ROOT)],
                                capture_output=True, text=True, env=clean_env())
        self.assertEqual(result.returncode, 0, result.stderr)
        value = json.loads(result.stdout)
        self.assertTrue(any('python312.dll' in p for p in value['modules']))
        value['modules']['c:\\unregistered.dll'] = '0' * 64
        anchor = self.tmp / 'anchor.json'
        anchor.write_text(json.dumps(value), encoding='utf-8')
        args = ['--verify', str(anchor), '--root', str(ROOT)]
        self.assertEqual(subprocess.run(base + args, capture_output=True, env=clean_env()).returncode, 20)
        anchor.write_text(result.stdout, encoding='utf-8')
        env = clean_env()
        env['PYTHONPATH'] = str(self.tmp)
        self.assertEqual(subprocess.run(base + args, capture_output=True, env=env).returncode, 20)


class HttpTargetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='boundary-http-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def target(self):
        process = subprocess.Popen([PYTHON, '-I', '-B', '-S', str(ROOT / 'gate/http_target.py'),
                                    '--db', str(self.tmp / 'target.db')],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=clean_env())
        url = json.loads(process.stdout.readline())['url']
        client = http_target.HttpTargetClient(url)
        self.addCleanup(process.communicate, timeout=10)
        self.addCleanup(process.terminate)
        return client, self.tmp / 'target.db'

    def test_http_same_key_concurrent(self):
        client, path = self.target()
        value = request()
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: client.apply(**value), range(12)))
        self.assertTrue(all(code == 200 for code, body in results))
        self.assertTrue(all(body == results[0][1] for code, body in results))
        self.assertEqual(client.state(), (200, {'version': 1, 'effects': 1}))
        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM effects').fetchone()[0], 1)

    def test_http_conflict_deadline(self):
        client, _ = self.target()
        self.assertEqual(client.apply(**request())[0], 200)
        self.assertEqual(client.apply(**request('stale', 0))[0], 409)
        late = request('late', 1)
        late['deadline_ts'] = time.time() - 1
        self.assertEqual(client.apply(**late)[0], 410)
        self.assertEqual(client.state()[1], {'version': 1, 'effects': 1})

    def test_http_same_key_payload_conflict(self):
        client, _ = self.target()
        value = request()
        value['payload'] = {'a': 1, 'b': 2}
        original = client.apply(**value)
        self.assertEqual(original[0], 200)
        value['payload'] = {'b': 2, 'a': 1}
        self.assertEqual(client.apply(**value), original)
        value['payload'] = {'a': 9, 'b': 2}
        code, body = client.apply(**value)
        self.assertEqual((code, body['reason']), (409, 'idempotency_payload_conflict'))
        self.assertEqual(client.lookup('a'), original)
        self.assertEqual(client.state()[1], {'version': 1, 'effects': 1})

    def test_http_response_loss_and_lookup(self):
        client, _ = self.target()
        path = self.tmp / 'caller.db'
        with closing(sqlite3.connect(path)) as conn:
            conn.execute('PRAGMA journal_mode=DELETE')
            conn.execute('PRAGMA synchronous=EXTRA')
            conn.executescript("CREATE TABLE ownership(state TEXT,reserved INTEGER,slot INTEGER);")
            conn.execute("INSERT INTO ownership VALUES('IN_FLIGHT',7,1)")
            conn.commit()
        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(conn.execute('SELECT * FROM ownership').fetchone(), ('IN_FLIGHT', 7, 1))
            code, result = client.apply(**request(drop_response=True))
            self.assertEqual((code, result['exit_code']), (22, 22))
            self.assertTrue(result['retain_reservation'] and result['retain_slot'])
            conn.execute("UPDATE ownership SET state='UNKNOWN'")
            conn.commit()
        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(conn.execute('SELECT * FROM ownership').fetchone(), ('UNKNOWN', 7, 1))
            # No second /apply: only authoritative lookup resolves uncertainty.
            code, authoritative = client.lookup('a')
            self.assertEqual((code, authoritative['state']), (200, 'CONFIRMED'))
            conn.execute('BEGIN IMMEDIATE')
            conn.execute("UPDATE ownership SET state='CONFIRMED',reserved=0,slot=0")
            conn.commit()
        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(conn.execute('SELECT * FROM ownership').fetchone(), ('CONFIRMED', 0, 0))
        self.assertEqual(client.state()[1]['effects'], 1)


class HighWaterMarkTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='boundary-hwm-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def database(self, path):
        conn = sqlite3.connect(path)
        conn.execute('PRAGMA journal_mode=DELETE')
        conn.execute('PRAGMA synchronous=EXTRA')
        conn.execute('PRAGMA foreign_keys=ON')
        schema = (ROOT / 'gate/schema.sql').read_text(encoding='utf-8')
        conn.executescript(schema)
        conn.execute('INSERT INTO meta VALUES(1,?,?)', ('business-one', hashlib.sha256(schema.encode()).hexdigest()))
        conn.execute("INSERT INTO project VALUES('p','registry')")
        conn.commit()
        self.assertEqual(conn.execute('PRAGMA journal_mode').fetchone()[0], 'delete')
        self.assertEqual(conn.execute('PRAGMA synchronous').fetchone()[0], 3)
        return conn

    def append(self, conn, label):
        row = conn.execute('SELECT seq,sha FROM ledger_events ORDER BY seq DESC LIMIT 1').fetchone()
        value = dict(seq=row[0] + 1 if row else 1, event_id=label, project_id='p',
                     action_id=None, request_id=None, event_type='test', created_ms=1,
                     payload_json='{}', prev_sha=row[1] if row else '0' * 64)
        conn.execute('INSERT INTO ledger_events VALUES(?,?,?,?,?,?,?,?,?,?)',
                     (*value.values(), hwm.digest(value)))
        conn.commit()

    def test_hwm_missing_anchor_refused(self):
        anchor = self.tmp / 'anchor.json'
        with closing(self.database(self.tmp / 'business.db')) as conn:
            self.append(conn, 'one')
            with self.assertRaises(hwm.RecoveryViolation) as caught:
                hwm.verify_recovery(conn, anchor)
            self.assertEqual(caught.exception.exit_code, 24)
            self.assertFalse(anchor.exists())
            hwm.initialize_anchor(conn, anchor)
            with self.assertRaises(hwm.RecoveryViolation):
                hwm.initialize_anchor(conn, anchor)
            anchor.unlink()
            with self.assertRaises(hwm.RecoveryViolation) as caught:
                hwm.verify_recovery(conn, anchor)
            self.assertEqual(caught.exception.exit_code, 24)
            self.assertFalse(anchor.exists())

    def test_hwm_attacks(self):
        for attack in ('rollback', 'truncate', 'fork'):
            with self.subTest(attack=attack):
                case = Path(tempfile.mkdtemp(prefix='hwm-attack-', dir=str(self.tmp)))
                path, anchor = case / 'business.db', case / 'external/anchor.json'
                conn = self.database(path)
                try:
                    self.append(conn, 'one')
                    hwm.initialize_anchor(conn, anchor)
                    backup = case / 'old.db'
                    with closing(sqlite3.connect(backup)) as dest:
                        conn.backup(dest)
                    self.append(conn, 'two')
                    hwm.verify_recovery(conn, anchor)
                    if attack == 'rollback':
                        conn.close()
                        shutil.copyfile(backup, path)
                        conn = sqlite3.connect(path)
                    elif attack == 'truncate':
                        conn.execute('DROP TRIGGER keep_ledger_events_delete')
                        conn.execute('DELETE FROM ledger_events WHERE seq=2')
                        conn.commit()
                    else:
                        conn.execute('DROP TRIGGER keep_ledger_events_delete')
                        conn.execute('DELETE FROM ledger_events WHERE seq=2')
                        conn.commit()
                        self.append(conn, 'fork')
                    with self.assertRaises(hwm.RecoveryViolation) as caught:
                        hwm.verify_recovery(conn, anchor)
                    self.assertEqual(caught.exception.exit_code, 24)
                finally:
                    conn.close()

    def test_hwm_legal_progress_and_corrupt_anchor(self):
        conn = self.database(self.tmp / 'business.db')
        anchor = self.tmp / 'anchor.json'
        try:
            self.append(conn, 'one')
            first = hwm.initialize_anchor(conn, anchor)
            self.assertEqual(hwm.verify_recovery(conn, anchor), first)
            self.append(conn, 'two')
            self.assertEqual(hwm.verify_recovery(conn, anchor)['event_seq'], 2)
            records = json.loads(anchor.read_text())
            records[-1]['event_seq'] = 99
            anchor.write_text(json.dumps(records), encoding='utf-8')
            with self.assertRaises(hwm.RecoveryViolation):
                hwm.verify_recovery(conn, anchor)
        finally:
            conn.close()

    def test_hwm_preserves_callers_outer_transaction(self):
        with closing(sqlite3.connect(self.tmp / 'outer.db')) as conn:
            conn.execute('CREATE TABLE caller(value TEXT)')
            conn.execute("INSERT INTO caller VALUES('uncommitted')")
            with self.assertRaises(hwm.RecoveryViolation):
                hwm.verify_recovery(conn, self.tmp / 'unused-anchor.json')
            self.assertTrue(conn.in_transaction)
            self.assertEqual(conn.execute('SELECT value FROM caller').fetchall(), [('uncommitted',)])
            conn.commit()
            self.assertFalse(conn.in_transaction)
            self.assertEqual(conn.execute('SELECT value FROM caller').fetchall(), [('uncommitted',)])


if __name__ == '__main__':
    unittest.main()