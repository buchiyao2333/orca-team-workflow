"""Version-bound evidence from independent native and runner authorities."""
from contextvars import ContextVar
from dataclasses import asdict
from pathlib import Path
import hashlib
import json
import time
import uuid
from .types import GateError, Fingerprint, VerifiedEvidence, CloseDecision, Request, canonical, digest
from .validation import loads, validate
from .store import Store
from .orca_native import gateway_guard
CURRENT = ContextVar('gate_evidence')

CHECK_KINDS = ('assert', 'raises', 'helper', 'check')

def freeze(manifest, env_sha, scope_sha):
    body = loads(manifest.canonical_json)
    validate(body, 'manifest.schema.json', 'freeze')
    # Schema owns the shape; environment and scope are also part of the final digest.
    frozen = canonical(dict(manifest=body, env_sha=env_sha, scope_sha=scope_sha))
    return Fingerprint(hashlib.sha256(frozen.encode()).hexdigest(), frozen)

def verify_runner(run, expected_ids, expected_mutants=None, oracle_map=None):
    from collections import Counter
    raw = run.get('raw_exit')
    if raw in (1, 2, 3, 4, 5, 6):
        raise GateError(raw, 'TEST_EXIT')
    expected = set(expected_ids)
    mutants = expected_mutants if expected_mutants is not None else []
    oracles = oracle_map if oracle_map is not None else {}
    if (raw != 0 or not expected or len(expected_ids) != len(expected)
            or run.get('finished') is not True or run.get('collected', 0) <= 0
            or run.get('collected') != len(expected)
            or set(run.get('collected_ids', [])) != expected
            or set(run.get('executed', [])) != expected
            or len(run.get('executed', [])) != len(expected)
            or set(run.get('passed', [])) != expected
            or run.get('skipped', 0) or run.get('empty_assertions', True)
            or run.get('bad_events', 1) != 0
            or not mutants or len(mutants) != len(set(mutants))
            or Counter(run.get('mutants', [])) != Counter(mutants)
            or Counter(run.get('killed', [])) != Counter(mutants)
            or any(Counter(run.get(k, [])) != Counter(expected_ids) for k in ('collected_ids','executed','passed'))
            or not oracles or set(oracles) != expected
            or any(not v for v in oracles.values())
            or run.get('oracles') != oracles):
        raise GateError(25, 'runner false green')
    return True

def verify_behavior(run, ids, mutants, frozen=None):
    """Map actually executed nodes, behavior IDs and mutation failure sites back
    to the frozen mapping; static extraction alone can never satisfy this."""
    from collections import Counter
    frozen = frozen or {}
    behavior = run.get('behavior_results', {})
    mutation = run.get('mutation_results', {})
    if not isinstance(behavior, dict) or not behavior or set(behavior) != set(ids):
        raise GateError(25, 'behavior case set mismatch')
    if run.get('bad_events', 1) != 0:
        raise GateError(25, 'bad events: skip/xfail/xpass/error')
    if run.get('skipped', 1) or run.get('xfailed') or run.get('xpassed') or run.get('errors') or run.get('failed'):
        raise GateError(25, 'non-passing report')
    executed = set(run.get('executed', []))
    case_nodes = frozen.get('case_nodes') or {}
    case_oracles = frozen.get('case_oracles') or {}
    mutant_map = frozen.get('mutant_map') or {}
    mutation_shas = frozen.get('mutation_sha') or {}
    anchors = frozen.get('anchors') or {}
    seen_nodes = set()
    for case in sorted(behavior):
        r = behavior[case]
        if not isinstance(r, dict) or r.get('status') != 'PASS':
            raise GateError(25, 'behavior not pass: ' + str(case))
        nodes, checks, oracles = r.get('nodes'), r.get('checks'), r.get('oracles')
        if (not isinstance(nodes, list) or not nodes or len(nodes) != len(set(nodes))
                or not set(nodes) <= executed):
            raise GateError(25, 'behavior node drift: ' + str(case))
        if case_nodes:
            expected_nodes = set(case_nodes.get(case, []))
            if not expected_nodes or set(nodes) != expected_nodes:
                raise GateError(25, 'behavior node misaligned: ' + str(case))
        if not isinstance(checks, dict) or set(checks) != set(nodes):
            raise GateError(25, 'behavior checks missing: ' + str(case))
        actual = {}
        for node in nodes:
            items = checks.get(node)
            if not isinstance(items, list) or not items:
                raise GateError(25, 'empty behavior check: ' + node)
            for item in items:
                if (not isinstance(item, dict) or type(item.get('line')) is not int or item['line'] <= 0
                        or item.get('kind') not in CHECK_KINDS
                        or not isinstance(item.get('source'), str) or not item['source'].strip()):
                    raise GateError(25, 'malformed behavior check: ' + node)
                actual[(node, item['line'])] = item
            seen_nodes.add(node)
        if not isinstance(oracles, dict) or not oracles:
            raise GateError(25, 'missing behavior oracles: ' + str(case))
        for oid, ref in oracles.items():
            if (not isinstance(oid, str) or not oid or not isinstance(ref, dict)
                    or ref.get('node') not in nodes
                    or (ref.get('node'), ref.get('line')) not in actual):
                raise GateError(25, 'oracle not executed: ' + str(case))
        required = case_oracles.get(case)
        if required and not set(required) <= set(oracles):
            raise GateError(25, 'frozen oracle not executed: ' + str(case))
    if len(seen_nodes) != sum(len(behavior[c]['nodes']) for c in behavior):
        raise GateError(25, 'behavior node duplicated across cases')
    if not mutants or Counter(mutation.get('mutants', [])) != Counter(mutants):
        raise GateError(25, 'mutation set mismatch')
    if Counter(mutation.get('killed', [])) != Counter(mutants):
        raise GateError(25, 'mutation not killed')
    checks_map = mutation.get('oracle_checks', {})
    if not isinstance(checks_map, dict) or set(checks_map) != set(mutants):
        raise GateError(25, 'mutation oracle checks missing')
    for mid in mutants:
        entries = checks_map[mid]
        if not isinstance(entries, list) or not entries:
            raise GateError(25, 'empty mutation check: ' + str(mid))
        spec = mutant_map.get(mid) or {}
        for ch in entries:
            if (not isinstance(ch, dict) or ch.get('baseline') != 'PASS'
                    or ch.get('mutant') != 'FAIL' or not ch.get('oracle')):
                raise GateError(25, 'mutation oracle diverged: ' + str(mid))
            if spec.get('oracle') and ch.get('oracle') != spec['oracle']:
                raise GateError(25, 'mutation oracle misaligned: ' + str(mid))
            loc = ch.get('location')
            if (not isinstance(loc, dict) or not isinstance(loc.get('file'), str) or not loc['file']
                    or type(loc.get('anchor_line')) is not int or loc['anchor_line'] <= 0
                    or not isinstance(loc.get('anchor_expression'), str) or not loc['anchor_expression']
                    or not isinstance(loc.get('mutant_expression'), str) or not loc['mutant_expression']
                    or type(loc.get('oracle_line')) is not int or loc['oracle_line'] <= 0):
                raise GateError(25, 'mutation failure location missing: ' + str(mid))
            if mutation_shas and loc.get('mutation_sha') != mutation_shas.get(mid):
                raise GateError(25, 'mutation identity misaligned: ' + str(mid))
            anchor = anchors.get(mid)
            if anchor and any(loc.get(k) != anchor.get(k) for k in
                              ('file', 'anchor_line', 'anchor_expression', 'mutant_expression')):
                raise GateError(25, 'mutation anchor misaligned: ' + str(mid))
    return True

class Evidence:
    def __init__(self, connection, native, runner_lookup=None):
        self.conn, self.native, self.runner_lookup = connection, native, runner_lookup

    def _record_rejection(self, body, attempt, expected, code, reason):
        """Immutable audit of every rejected receipt; a genuinely failing receipt
        also lands in ``evidence`` so a later close can never ignore it."""
        if attempt is None:
            return
        attribution_ok = ((attempt['project_id'], attempt['item_id'], attempt['delivery_id'])
                          == (expected.project, expected.item, expected.delivery))
        fingerprint_ok = all(body.get(field) == value for field, value in
                             [('V', expected.content_sha), ('env_sha', expected.env_sha),
                              ('suite_sha', expected.suite_sha), ('scope_sha', expected.scope_sha),
                              ('policy_sha', expected.policy_sha)])
        bound_ok = all(body.get(k) == attempt[v] for k, v in
                      [('sid', 'sid'), ('native_task', 'native_task'),
                       ('work_rev', 'rev'), ('input_v', 'input_v')])
        failing = body.get('verdict') != 'PASS' or body.get('raw_exit') not in (0,)
        key = digest(['evidence-reject', body.get('run_id'), body.get('dispatch'), body.get('native_task'),
                      body.get('sid'), body.get('work_rev'), body.get('verdict'), body.get('raw_exit'),
                      code, reason])
        def step(c):
            last = c.execute('SELECT seq,sha FROM ledger_events ORDER BY seq DESC LIMIT 1').fetchone()
            seq, prev = (last[0] + 1, last[1]) if last else (1, '0' * 64)
            payload = dict(run_id=body.get('run_id'), dispatch=body.get('dispatch'),
                           verdict=body.get('verdict'), raw_exit=body.get('raw_exit'),
                           work_rev=body.get('work_rev'), code=code, reason=reason)
            row = dict(seq=seq, event_id=uuid.uuid4().hex, project_id=attempt['project_id'],
                       action_id=attempt['action_id'], request_id=None,
                       event_type='EVIDENCE_REJECTED', created_ms=time.time_ns() // 1000000,
                       payload_json=canonical(payload), prev_sha=prev)
            c.execute('INSERT INTO ledger_events VALUES(?,?,?,?,?,?,?,?,?,?)',
                      (*row.values(), digest(row)))
            if failing and attribution_ok and fingerprint_ok and bound_ok and body.get('run_id'):
                artifact = digest(body)
                old = c.execute('SELECT artifact_sha FROM evidence WHERE run_id=?', (body['run_id'],)).fetchone()
                if old is not None and old['artifact_sha'] != artifact:
                    raise GateError(24, 'run ID payload conflict')
                c.execute("INSERT OR IGNORE INTO fingerprints VALUES(?,'artifact',?)", (artifact, canonical(body)))
                c.execute('INSERT OR IGNORE INTO evidence VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                          (body['run_id'], body['dispatch'], body['V'], body['env_sha'], body['suite_sha'],
                           body['scope_sha'], body['policy_sha'], 'FAIL', int(bool(body.get('blind'))),
                           body.get('raw_exit'), artifact, body.get('finished_ms', 0)))
            return {'seq': seq}
        Store(self.conn).transact(Request('evidence-reject:' + key, key), step)

    def verify_receipt(self, run, expected):
        body = loads(run.canonical_json)
        validate(body, 'manifest.schema.json', 'evidence')
        attempt = self.conn.execute('SELECT a.*,w.role,w.project_id,w.item_id,w.delivery_id,w.held,w.failures,'
                                    'w.head AS work_head,w.rev AS current_rev FROM attempt a JOIN work w USING(k) '
                                    'WHERE dispatch=?', (body['dispatch'],)).fetchone()
        runner = None
        try:
            for field, value in [('V', expected.content_sha), ('env_sha', expected.env_sha),
                                 ('scope_sha', expected.scope_sha), ('policy_sha', expected.policy_sha),
                                 ('suite_sha', expected.suite_sha)]:
                if body[field] != value:
                    raise GateError(21, 'stale evidence: ' + field)
            if attempt is None:
                raise GateError(24, 'unknown dispatch')
            if (attempt['project_id'], attempt['item_id'], attempt['delivery_id']) != (expected.project, expected.item, expected.delivery):
                raise GateError(24, 'evidence attribution')
            if any(body[k] != attempt[v] for k, v in
                   [('sid', 'sid'), ('native_task', 'native_task'), ('work_rev', 'rev'), ('input_v', 'input_v')]):
                raise GateError(24, 'attempt binding')
            if (attempt['current_rev'] != attempt['rev'] or attempt['held']
                    or attempt['failures'] >= 3 or attempt['work_head'] != attempt['input_v']):
                raise GateError(21, 'attempt no longer current')
            self.native.verify(Path(run.native_receipt_ref).read_text(encoding='utf-8'),
                               dict(dispatch_id=body['dispatch'], task_id=body['native_task'],
                                    sid=body['sid'], role=attempt['role'], k=attempt['k'],
                                    rev=body['work_rev'], input_v=body['input_v']))
            if attempt['role'] in ('tester', 'reviewer') and (not body['blind'] or not run.blind_commitment):
                raise GateError(25, 'missing blind commitment')
            if self.runner_lookup is None:
                raise GateError(21, 'runner authority unavailable')
            runner = self.runner_lookup(run.raw_runner_ref)
            gateway_guard(runner.get('gateway'))
            for key, value in [('V',expected.content_sha),('env_sha',expected.env_sha),
                               ('suite_sha',expected.suite_sha),('scope_sha',expected.scope_sha),
                               ('policy_sha',expected.policy_sha),('dispatch',body['dispatch'])]:
                if runner.get(key) != value:
                    raise GateError(21, 'runner fingerprint mismatch: ' + key)
            if digest(runner) != body['events_sha']:
                raise GateError(25, 'raw runner artifact mismatch')
            suite = self.conn.execute("SELECT manifest_json FROM fingerprints WHERE sha=? AND kind='suite'", (expected.suite_sha,)).fetchone()
            if suite is None:
                raise GateError(21, 'suite unavailable')
            suite = loads(suite[0])
            validate(suite, 'manifest.schema.json', 'suite')
            ids = [c['case_id'] for c in suite['cases']]
            case_oracles = {c['case_id']: c['oracles'] for c in suite['cases']}
            if any(m['case_id'] not in case_oracles or m['oracle'] not in case_oracles[m['case_id']]
                   for m in suite['mutants']):
                raise GateError(25,'frozen mutation oracle mismatch')
            if runner.get('raw_exit') != body['raw_exit']:
                raise GateError(25, 'raw exit differs')
            verify_runner(runner, ids, [m['mutation_id'] for m in suite['mutants']],
                          {c['case_id']:c['oracles'] for c in suite['cases']})
            frozen = dict(case_oracles=case_oracles,
                          mutant_map={m['mutation_id']: {'case_id': m['case_id'], 'oracle': m['oracle']}
                                      for m in suite['mutants']},
                          mutation_sha={m['mutation_id']: m['mutation_sha'] for m in suite['mutants']})
            verify_behavior(runner, ids, [m['mutation_id'] for m in suite['mutants']], frozen)
            if body['verdict'] != 'PASS' or body['finished_ms'] < body['started_ms'] or body['raw_exit'] != 0:
                raise GateError(25, 'nonpassing receipt')
        except BaseException as exc:
            code = exc.code if isinstance(exc, GateError) else 25
            self._record_rejection(body, attempt, expected, code, str(exc))
            raise
        artifact = digest(body)
        key = digest(asdict(run))
        def step(c):
            old = c.execute('SELECT * FROM evidence WHERE run_id=?', (body['run_id'],)).fetchone()
            if old and old['artifact_sha'] != artifact:
                raise GateError(24, 'run ID payload conflict')
            c.execute("INSERT OR IGNORE INTO fingerprints VALUES(?,'artifact',?)", (artifact, canonical(body)))
            c.execute('INSERT OR IGNORE INTO evidence VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                      (body['run_id'], body['dispatch'], body['V'], body['env_sha'], body['suite_sha'],
                       body['scope_sha'], body['policy_sha'], body['verdict'], int(body['blind']),
                       body['raw_exit'], artifact, body['finished_ms']))
            return {}
        Store(self.conn).transact(Request('evidence:' + key, key), step)
        return VerifiedEvidence(body['run_id'], body['verdict'], expected)

    def _decision(self, expected):
        c = self.conn
        scope = c.execute('SELECT * FROM scope WHERE scope_id=? AND project_id=?',
                          (expected.delivery, expected.project)).fetchone()
        if scope is None or (scope['revision'], scope['snapshot_sha'], scope['head_sha']) != (expected.rev, expected.scope_sha, expected.content_sha):
            return CloseDecision('HOLD', ('scope version changed',))
        from .scope import assert_current_freeze
        try:
            assert_current_freeze(c,expected.delivery,expected.scope_sha)
        except GateError:
            return CloseDecision('HOLD', ('cumulative scope changed',))
        scope_body = c.execute('SELECT manifest_json FROM fingerprints WHERE sha=?', (expected.scope_sha,)).fetchone()
        body = loads(scope_body[0])
        if body.get('incomplete', True):
            return CloseDecision('HOLD', ('incomplete scope',))
        roles = set(expected.required_roles) | set(body.get('required_roles', ['developer', 'tester', 'reviewer']))
        works = c.execute('SELECT * FROM work WHERE delivery_id=? AND project_id=? AND item_id=?',
                          (expected.delivery, expected.project, expected.item)).fetchall()
        if not works or any(w['held'] or w['failures'] >= 3 for w in works):
            return CloseDecision('BLOCK', ('work held',))
        if c.execute("SELECT 1 FROM action a JOIN work w USING(k) WHERE w.delivery_id=? AND "
                     "(a.state NOT IN ('CONFIRMED','REJECTED_NO_EFFECT') OR EXISTS "
                     "(SELECT 1 FROM reservations r WHERE r.action_id=a.action_id AND r.actual IS NULL))",
                     (expected.delivery,)).fetchone():
            return CloseDecision('HOLD', ('unsettled action',))
        receipts = c.execute('SELECT e.*,a.sid,a.input_v,a.rev AS attempt_rev,w.role,'
                             'w.rev AS current_rev,w.head AS work_head FROM evidence e '
                             'JOIN attempt a USING(dispatch) JOIN work w USING(k) WHERE w.delivery_id=? AND '
                             'w.project_id=? AND w.item_id=? ORDER BY e.finish_ms DESC,e.run_id',
                             (expected.delivery, expected.project, expected.item)).fetchall()
        by_role = {}
        for r in receipts:
            by_role.setdefault(r['role'], []).append(r)
        selected = {}
        for role, rows in by_role.items():
            latest = max(r['finish_ms'] for r in rows)
            same_time = [r for r in rows if r['finish_ms'] == latest]
            if len({(r['verdict'], r['raw_exit']) for r in same_time}) > 1:
                return CloseDecision('HOLD', ('conflicting evidence at same time',))
            selected[role] = sorted(same_time, key=lambda r: r['run_id'])[0]
        if not roles <= set(selected):
            return CloseDecision('HOLD', ('required roles missing',))
        dispatches, sessions = set(), set()
        for role in sorted(roles):
            r = selected[role]
            if any(r[k] != v for k, v in [('content_sha', expected.content_sha), ('env_sha', expected.env_sha),
                                        ('scope_sha', expected.scope_sha), ('policy_sha', expected.policy_sha),
                                        ('suite_sha', expected.suite_sha)]):
                return CloseDecision('HOLD', ('latest evidence stale',))
            if r['verdict'] != 'PASS' or r['raw_exit'] != 0:
                return CloseDecision('HOLD', ('latest evidence failed',))
            if r['current_rev'] != r['attempt_rev'] or r['input_v'] != r['work_head']:
                return CloseDecision('HOLD', ('stale input head',))
            if role in ('tester','reviewer') and not r['blind']:
                return CloseDecision('HOLD', ('not blind',))
            dispatches.add(r['dispatch']); sessions.add(r['sid'])
        if len(dispatches) != len(roles) or len(sessions) != len(roles):
            return CloseDecision('BLOCK', ('independent dispatch/session collision',))
        return CloseDecision('READY', ())

    def check_close(self, expected, commit, approval_request=None):
        if not commit:
            self.conn.execute('BEGIN')
            try:
                return self._decision(expected)
            finally:
                self.conn.execute('ROLLBACK')
        key = digest([asdict(expected),approval_request])
        def authorize(c):
            import time
            if not approval_request:
                raise GateError(24,'close approval required')
            approval = c.execute('SELECT * FROM approvals WHERE approval_id=?',(approval_request['approval_id'],)).fetchone()
            if (approval is None or approval['project_id'] != expected.project
                    or approval['scope_sha'] != expected.scope_sha or approval['policy_sha'] != expected.policy_sha
                    or approval['request_sha'] != digest(approval_request)
                    or approval['expires_ms'] <= time.time_ns()//1000000
                    or c.execute('SELECT 1 FROM revocation WHERE approval_id=?',(approval_request['approval_id'],)).fetchone()):
                raise GateError(24,'close approval invalid')
            decision = self._decision(expected)
            if decision.status != 'READY':
                raise GateError(24 if decision.status == 'BLOCK' else 21,'close evidence changed')
        def step(c):
            authorize(c)
            decision = self._decision(expected)
            if decision.status != 'READY':
                raise GateError(24 if decision.status == 'BLOCK' else 21, ';'.join(decision.reasons))
            c.execute('INSERT OR IGNORE INTO close_record VALUES(?,?,?,?,?)',
                      ('close:' + key, expected.delivery, expected.rev, expected.content_sha, canonical(asdict(expected))))
            c.execute('UPDATE scope SET sealed=1 WHERE scope_id=? AND revision=?',
                      (expected.delivery, expected.rev))
            return {}
        Store(self.conn).transact(Request('close:' + key, key), step, revalidate=authorize)
        return CloseDecision('READY', ())

def verify_receipt(run, expected):
    return CURRENT.get().verify_receipt(run, expected)

def check_close(expected, commit):
    return CURRENT.get().check_close(expected, commit)