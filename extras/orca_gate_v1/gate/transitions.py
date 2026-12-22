"""T1 reserves; T2 commits one ephemeral send right; T3 reconciles, never resends."""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import asdict
import json
import re
import time
import uuid

from .store import Store, ACTIVE_REQUEST
from .authorization import consume_nonce
from .types import (ActionRecord, AuthoritativeUsage, DispatchRequest, FrozenRequest,
                    GateError, Request, SendGrant, Settlement, TargetObservation, canonical, digest)

CURRENT = ContextVar('gate_engine')
_GRANTS: dict[object, tuple[str, str]] = {}


def consume_grant(frozen: FrozenRequest, grant: SendGrant):
    registered = _GRANTS.pop(grant.grant_token, None)
    if registered != (frozen.action_id, frozen.request_sha):
        raise GateError(24, 'no live one-use send grant')
    if (grant.action_id, grant.request_sha) != registered:
        raise GateError(24, 'grant payload mismatch')


def _one(cursor):
    if cursor.rowcount != 1:
        raise GateError(24, 'revision/state conflict')


class Engine:
    def __init__(self, connection, target):
        self.conn = connection
        self.store = Store(connection)
        if not getattr(target, 'local_fixture', False):
            raise GateError(21, 'no approved production target adapter')
        self.target = target

    def action(self, action_id):
        row = self.conn.execute('SELECT * FROM action WHERE action_id=?', (action_id,)).fetchone()
        if row is None:
            raise GateError(24, 'unknown action')
        return ActionRecord(row['action_id'], row['request_sha'], row['state'], row['rev'], row['terminal_ref'])

    def _event(self, conn, action_id, event_type, payload):
        project = conn.execute('SELECT w.project_id FROM action a JOIN work w ON w.k=a.k WHERE a.action_id=?',
                               (action_id,)).fetchone()[0]
        last = conn.execute('SELECT seq,sha FROM ledger_events ORDER BY seq DESC LIMIT 1').fetchone()
        seq, prev = (last[0] + 1, last[1]) if last else (1, '0' * 64)
        created = time.time_ns() // 1000000
        event_id = uuid.uuid4().hex
        body = dict(seq=seq, event_id=event_id, project_id=project, action_id=action_id,
                    request_id=ACTIVE_REQUEST.get(), event_type=event_type, created_ms=created, payload_json=canonical(payload), prev_sha=prev)
        conn.execute('INSERT INTO ledger_events VALUES(?,?,?,?,?,?,?,?,?,?)',
                     (*body.values(), digest(body)))

    def _validate(self, req):
        f = req.frozen
        # Fields carrying identifiers are strict ASCII. Payload is a frozen JSON string.
        for name in ('action_id', 'k', 'kind', 'logical_slot', 'claim_key', 'approval_id', 'nonce',
                     'issuer', 'principal', 'audience', 'resource_id', 'expected_version'):
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}', getattr(f, name)):
                raise GateError(10, f'invalid ID: {name}')
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}', req.request_id):
            raise GateError(10, 'invalid request ID')
        for name in ('scope_sha', 'policy_sha', 'content_sha'):
            if not re.fullmatch('[0-9a-f]{64}', getattr(f, name)):
                raise GateError(10, f'invalid digest: {name}')
        if f.kind != 'protected_write' or f.audience != 'fixture':
            raise GateError(21, 'Step 3.0 only enables protected_write to fixture')
        if type(req.expected_work_rev) is not int or req.expected_work_rev < 0:
            raise GateError(10, 'invalid work revision')
        if type(f.slot_no) is not int or f.slot_no < 0 or not f.caps:
            raise GateError(10, 'invalid slot/caps')
        if len({c.bucket for c in f.caps}) != len(f.caps):
            raise GateError(10, 'duplicate budget bucket')
        for cap in f.caps:
            if type(cap.ceiling) is not int or not 0 <= cap.ceiling <= 10**15:
                raise GateError(10, 'invalid integer cap')
            for v in (cap.bucket, cap.unit, cap.period):
                if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}', v):
                    raise GateError(10, 'invalid budget metadata')
        if canonical(json.loads(f.payload)) != f.payload:
            raise GateError(10, 'payload must be canonical JSON')

    def _authority(self, conn, req):
        f = req.frozen
        w = conn.execute('SELECT * FROM work WHERE k=?', (f.k,)).fetchone()
        approval = conn.execute('SELECT * FROM approvals WHERE approval_id=?', (f.approval_id,)).fetchone()
        if w is None or approval is None:
            raise GateError(24, 'trusted work/approval absent')
        from .scope import assert_current_freeze
        assert_current_freeze(conn,w['delivery_id'],f.scope_sha)
        frozen_scope = conn.execute("SELECT manifest_json FROM fingerprints WHERE sha=? AND kind='scope'", (f.scope_sha,)).fetchone()
        if frozen_scope is None or json.loads(frozen_scope[0]).get('incomplete') is not False:
            raise GateError(21, 'incomplete frozen scope')
        scope = conn.execute('SELECT * FROM scope WHERE scope_id=?', (w['delivery_id'],)).fetchone()
        if (w['rev'] != req.expected_work_rev or w['held'] or w['failures'] >= 3
                or w['head'] != f.content_sha or w['scope_hash'] != f.scope_sha
                or w['policy_hash'] != f.policy_sha or scope['sealed']
                or scope['snapshot_sha'] != f.scope_sha or scope['head_sha'] != f.content_sha):
            raise GateError(24, 'work/scope/content freeze is stale')
        if (approval['project_id'] != w['project_id'] or approval['scope_sha'] != f.scope_sha
                or approval['policy_sha'] != f.policy_sha or approval['request_sha'] != f.request_sha
                or approval['issuer'] != f.issuer or approval['principal'] != f.principal
                or approval['audience'] != f.audience or approval['expires_ms'] <= time.time_ns() // 1000000
                or conn.execute('SELECT 1 FROM revocation WHERE approval_id=?', (f.approval_id,)).fetchone()):
            raise GateError(24, 'approval binding/expiry/revocation failed')
        return w

    def prepare(self, req: DispatchRequest) -> ActionRecord:
        self._validate(req)
        f = req.frozen
        def step(conn):
            old = conn.execute('SELECT * FROM action WHERE action_id=?', (f.action_id,)).fetchone()
            if old:
                if old['request_sha'] != f.request_sha:
                    raise GateError(24, 'action key reused with different payload')
                return {'action_id': f.action_id, 'rev': old['rev']}
            self._authority(conn, req)
            conn.execute('INSERT INTO action VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                         (f.action_id, f.k, f.kind, f.logical_slot, f.claim_key, f.request_sha,
                          canonical(asdict(f)), f.approval_id, f.expected_version, f.scope_sha, 'PREPARED', 0, None))
            consume_nonce(conn, f.issuer, f.nonce, f.action_id)
            for cap in f.caps:
                _one(conn.execute('UPDATE budget SET reserved=reserved+? WHERE budget_id=? AND dimension=? AND period=? '
                                  'AND spent+reserved+?<=cap',
                                  (cap.ceiling, cap.bucket, cap.unit, cap.period, cap.ceiling)))
                conn.execute('INSERT INTO reservations VALUES(?,?,?,NULL,NULL)', (f.action_id, cap.bucket, cap.ceiling))
            conn.execute('INSERT INTO slot VALUES(?,?,?)', (f.resource_id, f.slot_no, f.action_id))
            self._event(conn, f.action_id, 'PREPARED', asdict(f))
            return {'action_id': f.action_id, 'rev': 0}
        self.store.transact(Request(req.request_id, digest({'step': 'prepare', 'request': asdict(req.frozen),
                                                         'work_rev': req.expected_work_rev})), step)
        return self.action(f.action_id)

    def claim(self, req: DispatchRequest, expected_action_rev: int) -> SendGrant | ActionRecord:
        self._validate(req)
        f = req.frozen
        def step(conn):
            action = conn.execute('SELECT * FROM action WHERE action_id=?', (f.action_id,)).fetchone()
            if action is None or action['request_sha'] != f.request_sha:
                raise GateError(24, 'unprepared or mismatched request')
            if action['state'] != 'PREPARED':
                return {'action_id': f.action_id, 'rev': action['rev'], 'send': False}
            self._authority(conn, req)
            if not self.target.capabilities_ready:
                raise GateError(21, 'target conditions/dedup/reconciliation unavailable')
            if conn.execute('SELECT action_id FROM slot WHERE resource_id=? AND slot_no=?',
                            (f.resource_id, f.slot_no)).fetchone()[0] != f.action_id:
                raise GateError(24, 'slot ownership mismatch')
            for cap in f.caps:
                row = conn.execute('SELECT r.*, b.dimension,b.period FROM reservations r JOIN budget b USING(budget_id) '
                                   'WHERE action_id=? AND budget_id=?', (f.action_id, cap.bucket)).fetchone()
                if not row or row['cap'] != cap.ceiling or row['actual'] is not None:
                    raise GateError(24, 'reservation missing or changed')
            _one(conn.execute("UPDATE action SET state='IN_FLIGHT',rev=rev+1 WHERE action_id=? AND rev=? AND state='PREPARED'",
                              (f.action_id, expected_action_rev)))
            self._event(conn, f.action_id, 'CLAIMED', {'request_sha': f.request_sha})
            return {'action_id': f.action_id, 'rev': expected_action_rev + 1, 'send': True}
        result = self.store.transact(Request(req.request_id, digest({'step': 'claim', 'frozen': asdict(f),
                                                                    'expected_rev': expected_action_rev,
                                                                    'work_rev': req.expected_work_rev})), step)
        if result.replayed or not result.value['send']:
            return self.action(f.action_id)
        token = object()
        _GRANTS[token] = (f.action_id, f.request_sha)
        return SendGrant(f.action_id, f.request_sha, result.value['rev'], token)

    def _verified(self, obs):
        # Read the independent target journal before opening the short write transaction.
        actual = self.target.lookup(obs.action_id, obs.request_sha)
        if obs != actual:
            raise GateError(24, 'observation differs from independent target authority')

    def record(self, obs: TargetObservation, expected_action_rev: int) -> ActionRecord:
        self._verified(obs)
        key = digest(asdict(obs))
        def step(conn):
            row = conn.execute('SELECT * FROM action WHERE action_id=?', (obs.action_id,)).fetchone()
            if row is None or row['request_sha'] != obs.request_sha:
                raise GateError(24, 'target action/payload mismatch')
            if row['state'] in ('CONFIRMED', 'REJECTED_NO_EFFECT'):
                if row['state'] != obs.finality or row['terminal_ref'] != obs.evidence_ref:
                    raise GateError(24, 'conflicting terminal evidence')
                settled = self._settle_local(conn, obs.action_id, obs.usage_refs) if obs.usage_refs else True
                return {'action_id': obs.action_id, 'rev': row['rev'], 'over_cap': not settled}
            if row['state'] == 'UNKNOWN' and obs.finality == 'UNKNOWN':
                settled = self._settle_local(conn, obs.action_id, obs.usage_refs) if obs.usage_refs else True
                return {'action_id': obs.action_id, 'rev': row['rev'], 'over_cap': not settled}
            if obs.finality != 'UNKNOWN' and (not obs.evidence_ref or not obs.version_ref):
                raise GateError(24, 'terminal authority missing')
            if row['state'] not in ('IN_FLIGHT', 'UNKNOWN'):
                raise GateError(24, 'cannot reconcile unsent action')
            _one(conn.execute('UPDATE action SET state=?,rev=rev+1,terminal_ref=? WHERE action_id=? AND rev=?',
                              (obs.finality, obs.evidence_ref if obs.finality != 'UNKNOWN' else None,
                               obs.action_id, expected_action_rev)))
            self._event(conn, obs.action_id, 'UNKNOWN' if obs.finality == 'UNKNOWN' else 'TERMINAL', asdict(obs))
            settled = True
            if obs.finality != 'UNKNOWN' and obs.usage_refs:
                settled = self._settle_local(conn, obs.action_id, obs.usage_refs)
            return {'action_id': obs.action_id, 'rev': expected_action_rev + 1, 'over_cap': not settled}
        result = self.store.transact(Request('record:' + key, key), step)
        if result.value.get('over_cap'):
            raise GateError(24, 'authoritative usage exceeds cap; retain reservation and pause')
        return self.action(obs.action_id)

    def _settle_local(self, conn, action_id, usage):
        action = conn.execute('SELECT state FROM action WHERE action_id=?', (action_id,)).fetchone()
        if action is None or action[0] not in ('CONFIRMED', 'REJECTED_NO_EFFECT'):
            raise GateError(22, 'unknown action keeps its reservations')
        rows = conn.execute('SELECT r.*, b.dimension,b.period FROM reservations r JOIN budget b USING(budget_id) '
                            'WHERE action_id=? ORDER BY budget_id', (action_id,)).fetchall()
        if len(usage) != len(rows) or {u.bucket for u in usage} != {r['budget_id'] for r in rows}:
            raise GateError(24, 'usage must cover every reserved dimension exactly once')
        by_bucket = {u.bucket: u for u in usage}
        if len(by_bucket) != len(usage):
            raise GateError(24, 'duplicate usage bucket')
        for row in rows:
            u = by_bucket[row['budget_id']]
            if type(u.actual) is not int or u.actual < 0 or u.unit != row['dimension'] or u.period != row['period'] or not u.source_ref:
                raise GateError(24, 'invalid authoritative integer usage')
            if row['actual'] is not None and (row['actual'] != u.actual or row['bill_ref'] != u.source_ref):
                raise GateError(24, 'settlement replay changed bill')
        if any(by_bucket[r['budget_id']].actual > r['cap'] for r in rows):
            debt = {'usage': [asdict(u) for u in sorted(usage, key=lambda u:u.bucket)]}
            old = conn.execute("SELECT 1 FROM ledger_events WHERE action_id=? AND event_type='OVER_CAP_DEBT' AND payload_json=?",
                               (action_id,canonical(debt))).fetchone()
            if not old:
                conn.execute('UPDATE work SET held=1,rev=rev+1 WHERE k=(SELECT k FROM action WHERE action_id=?)', (action_id,))
                self._event(conn, action_id, 'OVER_CAP_DEBT', debt)
            return False
        changed = False
        for row in rows:
            if row['actual'] is not None:
                continue
            u = by_bucket[row['budget_id']]
            _one(conn.execute('UPDATE budget SET reserved=reserved-?,spent=spent+? WHERE budget_id=? AND reserved>=?',
                              (row['cap'], u.actual, row['budget_id'], row['cap'])))
            _one(conn.execute('UPDATE reservations SET actual=?,bill_ref=? WHERE action_id=? AND budget_id=? AND actual IS NULL',
                              (u.actual, u.source_ref, action_id, u.bucket)))
            changed = True
        if changed:
            # Fixture authoritative terminality also guarantees the old executor has stopped.
            conn.execute('DELETE FROM slot WHERE action_id=?', (action_id,))
            self._event(conn, action_id, 'SETTLED', {'usage': [asdict(u) for u in usage]})
        return True

    def settle(self, action_id: str, usage: tuple[AuthoritativeUsage, ...]) -> Settlement:
        action = self.action(action_id)
        obs = self.target.lookup(action_id, action.request_sha)
        if obs.finality not in ('CONFIRMED', 'REJECTED_NO_EFFECT') or obs.usage_refs != usage:
            raise GateError(22, 'authoritative final usage unavailable')
        key = digest({'action_id': action_id, 'usage': [asdict(u) for u in usage]})
        result = self.store.transact(Request('settle:' + key, key),
                                     lambda c: {'settled': self._settle_local(c, action_id, usage)})
        if not result.value['settled']:
            raise GateError(24, 'over-cap debt recorded; reservation retained')
        return Settlement(action_id, True, usage)


def prepare(req: DispatchRequest) -> ActionRecord:
    return CURRENT.get().prepare(req)


def claim(req: DispatchRequest, expected_action_rev: int) -> SendGrant | ActionRecord:
    return CURRENT.get().claim(req, expected_action_rev)


def record(obs: TargetObservation, expected_action_rev: int) -> ActionRecord:
    return CURRENT.get().record(obs, expected_action_rev)


def settle(action_id: str, usage: tuple[AuthoritativeUsage, ...]) -> Settlement:
    return CURRENT.get().settle(action_id, usage)
