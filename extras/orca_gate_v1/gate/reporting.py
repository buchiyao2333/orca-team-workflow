"""Schema-closed reports; JSON frontmatter is a YAML 1.2 subset."""
from .validation import loads, validate
from .types import GateError, canonical
import re

def _safe(body):
    raw = canonical(body)
    if re.search(r'(?i)(bearer\s|sk-[a-z0-9]{12}|password[=:]|api[_-]?key[=:]|-----BEGIN .*PRIVATE)', raw):
        raise GateError(25, 'sensitive report material')
    return raw

def build_report(snapshot):
    body = loads(snapshot.canonical_json)
    validate(body, 'evidence.schema.json', 'frontmatter')
    if body['as_of_seq'] != snapshot.as_of_seq:
        raise GateError(24, 'report snapshot sequence mismatch')
    raw = _safe(body)
    sections = ['做了什么', '能否用', '遗留', '我需做什么']
    text = ['ledger snapshot', body['verdict'], '; '.join(body['missing']) or 'none', 'review frozen evidence']
    return ('---\n' + raw + '\n---\n\n' + '\n\n'.join('## ' + k + '\n\n' + v for k,v in zip(sections,text)) + '\n').encode('utf-8')

def build_handoff(snapshot, target_role):
    body = loads(snapshot.canonical_json)
    validate(body, 'evidence.schema.json', 'handoff')
    if body['work_rev'] != snapshot.revision or body['K']['role'] != target_role:
        raise GateError(24, 'handoff role/revision mismatch')
    if target_role in ('tester', 'reviewer'):
        # Verified facts are the only free prose channel; other-role conclusions
        # must be omitted by the DB snapshot builder, not selectively redacted later.
        body = dict(body, verified_facts=[])
    raw = _safe(body)
    return ('---\n' + raw + '\n---\n\n## 做了什么\n\nFrozen handoff\n\n'
            '## 能否用\n\n' + body['next_action'] + '\n\n## 遗留\n\n' +
            '; '.join(body['unknowns']) + '\n\n## 我需做什么\n\nReview required gates\n').encode('utf-8')

def read_report_snapshot(connection, project_id, scope_id, env_sha):
    """One authoritative read transaction; missing native context remains explicit HOLD."""
    from .types import ReportSnapshot
    import time
    connection.execute('BEGIN')
    try:
        work=connection.execute('SELECT * FROM work WHERE project_id=? AND delivery_id=? ORDER BY k LIMIT 1',
                                (project_id,scope_id)).fetchone()
        if work is None:
            raise GateError(21,'report work unavailable')
        attempt=connection.execute('SELECT * FROM attempt WHERE k=? ORDER BY rev DESC LIMIT 1',(work['k'],)).fetchone()
        evidence=connection.execute('SELECT e.* FROM evidence e JOIN attempt a USING(dispatch) WHERE a.k=? '
                                    'ORDER BY e.finish_ms DESC LIMIT 1',(work['k'],)).fetchone()
        seq=connection.execute('SELECT COALESCE(MAX(seq),0) FROM ledger_events').fetchone()[0]
        missing=['execution model identity unavailable']
        if not attempt: missing.append('native dispatch unavailable')
        if not evidence: missing.append('version evidence unavailable')
        body=dict(schema='orca-gate/report/v1',
                  K={name:work[name] for name in ('project_id','item_id','task_id','subtask_id','stage','role','scope_hash','policy_hash')},
                  root_id=work['root_id'],delivery_id=work['delivery_id'],V=work['head'],
                  env_sha=env_sha,suite_sha=evidence['suite_sha'] if evidence else None,
                  scope_sha=work['scope_hash'],dispatch=attempt['dispatch'] if attempt else 'unbound',
                  native_task=attempt['native_task'] if attempt else 'unbound',
                  session=attempt['sid'] if attempt else 'unbound',model='unknown',effort=None,
                  as_of_seq=seq,generated_ms=time.time_ns()//1000000,verdict='HOLD',
                  guarantee='PATH_ONLY',test=None,
                  evidence_refs=[evidence['artifact_sha']] if evidence else [],missing=missing)
        return ReportSnapshot(canonical(body),seq)
    finally:
        connection.execute('ROLLBACK')
