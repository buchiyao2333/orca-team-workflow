"""Six strict JSON commands. Configuration is injected by a trusted launcher."""
import argparse
from dataclasses import asdict, replace
from pathlib import Path
import sys
from .types import GateError, DispatchRequest, SendGrant, digest, canonical
from .validation import loads, validate
from .bootstrap import open_checked, _runtime

class Runtime:
    def __init__(self, profile, target, *, operations=None, evidence=None, envelopes=None,
                 acceptances=None, initialization_approval=None):
        self.profile, self.target = profile, target
        self.operations = operations or {}
        self.evidence = evidence
        self.envelopes = envelopes or {}
        self.acceptances = acceptances or {}
        self.initialization_approval = initialization_approval

    def execute(self, request):
        command = request['command']
        if command == 'init-env':
            if request['mode'] == 'create' and (not self.initialization_approval or
                    request['approval_id'] != self.initialization_approval):
                raise GateError(24, 'initialization approval unavailable')
            conn = open_checked(replace(self.profile, initialize=request['mode'] == 'create'), True if request['mode'] == 'inspect' else False)
            conn.close()
            return {}
        from .transitions import Engine
        conn = open_checked(replace(self.profile, initialize=False), command == 'report')
        try:
            project = request['project_id']
            if not conn.execute('SELECT 1 FROM project WHERE project_id=?', (project,)).fetchone():
                raise GateError(24, 'unknown project')
            if command == 'dispatch':
                f = self.operations.get(request['operation_sha'])
                if f is None:
                    raise GateError(21, 'trusted operation not registered')
                w = conn.execute('SELECT project_id FROM work WHERE k=?', (f.k,)).fetchone()
                if w is None or w[0] != project or any(request[a] != getattr(f,b) for a,b in
                    [('work_key','k'),('scope_sha','scope_sha'),('approval_id','approval_id'),
                     ('kind','kind'),('logical_slot','logical_slot')]):
                    raise GateError(24, 'operation reference binding')
                engine = Engine(conn, self.target)
                prepared = engine.prepare(DispatchRequest(request['request_id'] + ':T1', f, request['expected_rev']))
                grant = engine.claim(DispatchRequest(request['request_id'] + ':T2', f, request['expected_rev']), prepared.rev)
                if isinstance(grant, SendGrant):
                    try:
                        obs = self.target.apply_on_target(f, grant)
                    except Exception as exc:
                        raise GateError(22, 'target outcome unknown; reconcile only') from exc
                    result = engine.record(obs, grant.claim_rev)
                else:
                    result = grant
                if result.state == 'REJECTED_NO_EFFECT':
                    raise GateError(24, 'target conditional conflict')
                if result.state != 'CONFIRMED':
                    raise GateError(22, 'effect unknown')
                if conn.execute('SELECT 1 FROM reservations WHERE action_id=? AND actual IS NULL',(result.action_id,)).fetchone():
                    raise GateError(22,'usage unknown')
                return dict(action_id=result.action_id, state=result.state)
            if command == 'reconcile':
                row = conn.execute('SELECT a.* FROM action a JOIN work w USING(k) WHERE a.action_id=? AND w.project_id=?',
                                   (request['action_id'], project)).fetchone()
                if row is None:
                    raise GateError(24, 'unknown project action')
                engine = Engine(conn, self.target)
                action = engine.action(row['action_id'])
                if request['mode'] == 'lookup':
                    action = engine.record(self.target.lookup(action.action_id, action.request_sha), action.rev)
                if action.state not in ('CONFIRMED','REJECTED_NO_EFFECT'):
                    raise GateError(22, 'effect unknown')
                if conn.execute('SELECT 1 FROM reservations WHERE action_id=? AND actual IS NULL', (action.action_id,)).fetchone():
                    raise GateError(22, 'usage unknown')
                return dict(action_id=action.action_id, state=action.state)
            if command == 'verify':
                if self.evidence is None:
                    raise GateError(21, 'native evidence authority unavailable')
                bundle = self.envelopes.get(request['evidence_sha'])
                if bundle is None:
                    raise GateError(21, 'evidence reference unavailable')
                envelope, expected = bundle
                if expected.project != project or loads(envelope.canonical_json)['dispatch'] != request['dispatch']:
                    raise GateError(24, 'evidence reference attribution')
                if request['mode'] == 'run-test':
                    raise GateError(21, 'independent runner requires native session launcher')
                result = self.evidence.verify_receipt(envelope, expected)
                return dict(artifact_sha=request['evidence_sha'])
            if command == 'accept':
                expected = self.acceptances.get(request['scope_id'])
                if expected is None or self.evidence is None:
                    raise GateError(21, 'frozen acceptance unavailable')
                if (expected.project, expected.rev, expected.content_sha) != (project, request['expected_rev'], request['content_sha']):
                    raise GateError(24, 'acceptance binding mismatch')
                decision = self.evidence.check_close(expected, request['mode'] == 'close', request if request['mode'] == 'close' else None)
                if decision.status != 'READY':
                    raise GateError(24 if decision.status == 'BLOCK' else 21, 'acceptance incomplete')
                return dict(status='CLOSED' if request['mode'] == 'close' else 'READY')
            if command == 'report':
                conn.execute('BEGIN')
                try:
                    seq = conn.execute('SELECT COALESCE(MAX(seq),0) FROM ledger_events').fetchone()[0]
                    if request['kind'] == 'audit':
                        rows = conn.execute('SELECT seq,event_type,sha FROM ledger_events WHERE project_id=? AND seq>? ORDER BY seq LIMIT ?',
                                            (project, request['after_seq'], request['limit'])).fetchall()
                    elif request['kind'] == 'action':
                        rows = conn.execute('SELECT a.action_id,a.state,a.rev FROM action a JOIN work w USING(k) WHERE w.project_id=? AND a.action_id=?',
                                            (project, request['subject_id'])).fetchall()
                    else:
                        rows = conn.execute('SELECT scope_id,revision,snapshot_sha FROM scope WHERE project_id=? AND scope_id=?',
                                            (project, request['subject_id'])).fetchall()
                    body = [dict(r) for r in rows]
                finally:
                    conn.execute('ROLLBACK')
                # Artifact digest of a redacted projection, no authority conferred.
                return dict(artifact_sha=digest(body), as_of_seq=seq,
                            next_cursor=body[-1]['seq'] if body and request['kind'] == 'audit' else None)
            raise GateError(10, 'unknown command')
        finally:
            conn.close()

def handle(command, raw, runtime=None):
    output = dict(schema='orca-gate/v1', command=None, request_id=None, code=0, status='OK',
                  reason='OK', guarantee='PATH_ONLY', raw_exit=None, as_of_seq=None,
                  action_id=None, state=None, scope_sha=None, env_sha=None,
                  artifact_sha=None, next_cursor=None, missing=[])
    try:
        req = loads(raw)
        validate(req, 'cli.schema.json', 'input')
        actual = 'accept' if command == 'close-check' else command
        if req['command'] != actual:
            raise GateError(10, 'command mismatch')
        output.update(command=actual, request_id=req['request_id'])
        if runtime is None:
            raise GateError(21, 'trusted launcher configuration unavailable')
        output.update(runtime.execute(req))
    except GateError as exc:
        output.update(code=exc.code, reason={10:'INVALID_INPUT',20:'ENV_MISMATCH',21:'HOLD',
                      22:'UNKNOWN',23:'DB_BUSY_HOLD',24:'BLOCK',25:'EVIDENCE_INVALID',
                      26:'STORE_QUARANTINED'}.get(exc.code, 'TEST_EXIT'),
                      status={21:'HOLD',22:'UNKNOWN',23:'HOLD',24:'BLOCK'}.get(exc.code, 'ERROR'))
        if exc.code in range(1,7):
            output['raw_exit'] = exc.code
    except Exception:
        output.update(code=26, reason='STORE_QUARANTINED', status='ERROR')
    validate(output, 'cli.schema.json', 'output')
    return output

def main(argv=None, runtime=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=['init-env','dispatch','verify','accept','close-check','reconcile','report'])
    parser.add_argument('--input', required=True)
    args = parser.parse_args(argv)
    try:
        if args.input == '-':
            raw = sys.stdin.buffer.read(1048577).decode('utf-8')
        else:
            path = Path(args.input)
            if not path.is_absolute():
                raise GateError(10, 'absolute input required')
            with path.open('rb') as source:
                raw = source.read(1048577).decode('utf-8')
        output = handle(args.command, raw, runtime)
    except (OSError, UnicodeError, GateError):
        output = handle(args.command, '', runtime)
    sys.stdout.write(canonical(output) + '\n')
    return output['code']

if __name__ == '__main__':
    raise SystemExit(main())
