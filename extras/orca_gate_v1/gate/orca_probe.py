"""Boundary #2: read-only Orca control-plane probe and tri-party receipt verifier.

The adapter only ever runs ``orca orchestration worker-list`` -- a read-only
query.  It never starts, stops, reuses, replies to, or otherwise mutates an
Orca worker or session.  Production stays behind ``production_enabled=false``;
this module is evidence tooling, not an enablement switch.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import re
import shutil
import subprocess

from .types import GateError

ROLES = ('developer', 'tester', 'reviewer')
_COMMITMENT = re.compile(r'[0-9a-f]{64}')
_REUSE_FIELDS = ('resume', 'resumed', 'fork', 'forked', 'retry_of', 'retryOf',
                 'session_reused', 'sessionReused',
                 'resumedFrom', 'resumed_from', 'forkedFrom', 'forked_from',
                 'parentSessionId', 'parent_session_id')
_READ_ONLY_SUBCOMMAND = ('orchestration', 'worker-list')


def _first(mapping, *names, default=None):
    if isinstance(mapping, dict):
        for name in names:
            if name in mapping and mapping[name] is not None:
                return mapping[name]
    return default


def _session_id(raw):
    direct = _first(raw, 'session_id', 'sessionId', 'sid')
    if direct is not None:
        return str(direct)
    resource = raw.get('resource') if isinstance(raw, dict) else None
    incarnation = _first(resource, 'endpointIncarnation', 'endpoint_incarnation')
    if incarnation is not None:
        text = str(incarnation)
        return text.split(':', 1)[1] if text.startswith('structured:') else text
    return None


def _reuse_markers(raw):
    markers = []
    # A record that was already normalized keeps its verdict: re-normalizing it
    # must never drop markers derived from fields the first pass consumed.
    existing = raw.get('reuse_markers') if isinstance(raw, dict) else None
    if isinstance(existing, (list, tuple)):
        markers.extend(str(marker) for marker in existing if marker)
    for field in _REUSE_FIELDS:
        if raw.get(field):
            markers.append(field)
    resource = raw.get('resource') if isinstance(raw.get('resource'), dict) else {}
    dispatch = _first(raw, 'dispatch_id', 'dispatchId')
    origin = _first(raw, 'originDispatchId', 'origin_dispatch_id',
                    default=resource.get('originDispatchId'))
    if origin and dispatch and origin != dispatch:
        markers.append('originDispatchId')
    prior = _first(raw, 'priorOwnerDispatchIds', 'prior_owner_dispatch_ids',
                   default=resource.get('priorOwnerDispatchIds'))
    if prior:
        markers.append('priorOwnerDispatchIds')
    attempts = _first(raw, 'recoveryAttemptCount', 'recovery_attempt_count',
                      default=resource.get('recoveryAttemptCount'))
    if isinstance(attempts, int) and not isinstance(attempts, bool) and attempts > 0:
        markers.append('recoveryAttemptCount')
    return tuple(dict.fromkeys(markers))


def normalize_worker(raw):
    """Normalize one authoritative worker record (concise or ``--full`` shape)."""
    if not isinstance(raw, dict):
        raise GateError(21, 'worker record shape')
    dispatch = _first(raw, 'dispatchId', 'dispatch_id')
    if not isinstance(dispatch, str) or not dispatch:
        raise GateError(21, 'worker dispatch id missing')
    task = _first(raw, 'taskId', 'task_id')
    projection = raw.get('projection') if isinstance(raw.get('projection'), dict) else {}
    provider = projection.get('provider') if isinstance(projection.get('provider'), dict) else {}
    agent = _first(raw, 'agent')
    if agent is None and provider.get('id'):
        agent = '%s/%s' % (provider.get('id'), provider.get('model'))
    return {
        'dispatch_id': dispatch,
        'task_id': task,
        'session_id': _session_id(raw),
        # No implicit role: an absent role must stay absent so verification can
        # refuse it instead of silently treating it as a generic worker.
        'role': _first(raw, 'role') or projection.get('role'),
        'version': _first(raw, 'version', 'input_v', 'inputV', 'rev'),
        'worker_state': _first(raw, 'workerState', 'worker_state', 'state'),
        'dispatch_status': _first(raw, 'dispatchStatus', 'dispatch_status'),
        'terminal_state': _first(raw, 'terminalState', 'terminal_state'),
        'liveness': _first(raw, 'liveness') or projection.get('liveness', {}).get('verdict'),
        'agent': agent,
        'reuse_markers': _reuse_markers(raw),
    }


def parse_worker_list(payload):
    """Parse the JSON printed by ``orca orchestration worker-list --json``."""
    if isinstance(payload, (str, bytes)):
        try:
            payload = json.loads(payload)
        except ValueError as exc:
            raise GateError(21, 'orca worker-list is not JSON') from exc
    if not isinstance(payload, dict) or payload.get('ok') is not True:
        raise GateError(21, 'orca worker-list did not report ok=true')
    result = payload.get('result')
    if not isinstance(result, dict) or not isinstance(result.get('workers'), list):
        raise GateError(21, 'orca worker-list result shape')
    records = [normalize_worker(raw) for raw in result['workers']]
    page = result.get('page')
    if page is None:
        page = {'nextCursor': result.get('nextCursor')}
    return {
        'records': records,
        'scope': result.get('scope'),
        'page': page,
        'counts': result.get('counts'),
        'warnings': list(result.get('warnings') or []),
    }


def probe_worker_list(limit=20, timeout=90, runner=None):
    """Run the read-only worker query and return a normalized, non-raising report.

    ``runner`` is injectable (``subprocess.run`` shape) for offline tests.  The
    returned dict always has ``available``/``ok``/``reason``; a missing CLI or a
    failed query is reported instead of raising so callers can record a HOLD.
    """
    executable = shutil.which('orca')
    if executable is None:
        return {'available': False, 'ok': False, 'reason': 'orca_unavailable',
                'records': [], 'command': None}
    if type(limit) is not int or not 1 <= limit <= 100:
        raise GateError(21, 'worker-list limit must be 1..100')
    command = [executable, 'orchestration', 'worker-list',
               '--json', '--full', '--limit', str(limit)]
    run = runner or subprocess.run
    try:
        proc = run(command, capture_output=True, text=True, encoding='utf-8',
                   errors='replace', timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {'available': True, 'ok': False,
                'reason': 'orca_query_failed: ' + type(exc).__name__,
                'records': [], 'command': command}
    if proc.returncode != 0:
        return {'available': True, 'ok': False,
                'reason': 'orca_exit_%d' % proc.returncode,
                'records': [], 'command': command,
                'stderr': (proc.stderr or '')[:500]}
    try:
        parsed = parse_worker_list(proc.stdout)
    except GateError as exc:
        return {'available': True, 'ok': False, 'reason': 'orca_parse_rejected: ' + str(exc),
                'records': [], 'command': command}
    return {'available': True, 'ok': True, 'reason': 'ok',
            'command': command, **parsed}


collect_worker_list = probe_worker_list


def _record_list(records):
    if isinstance(records, dict):
        values = []
        for value in records.values():
            if value is None:
                continue
            if not isinstance(value, dict):
                raise GateError(21, 'authoritative record mapping shape')
            item = dict(value)
            values.append(item)
        return values
    if not isinstance(records, (list, tuple)):
        raise GateError(21, 'authoritative records shape')
    return list(records)


def _receipt_list(receipts):
    if isinstance(receipts, dict):
        values = []
        for role in ROLES:
            value = receipts.get(role)
            if value is None:
                continue
            if not isinstance(value, dict):
                raise GateError(21, 'receipt mapping shape')
            item = dict(value)
            item.setdefault('role', role)
            values.append(item)
        return values
    if not isinstance(receipts, (list, tuple)):
        raise GateError(21, 'receipts shape')
    return list(receipts)


def _timestamp(value, role):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise GateError(21, 'missing blind submission time: ' + role)
        if text.endswith('Z'):
            text = text[:-1] + '+00:00'
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise GateError(21, 'invalid blind submission time: ' + role) from exc
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    raise GateError(21, 'missing blind submission time: ' + role)


def _commitment(receipt, role):
    raw = _first(receipt, 'commitment', 'blind_commitment', 'blindCommitment', 'blind_commitment_sha')
    if not isinstance(raw, str) or _COMMITMENT.fullmatch(raw.strip().lower()) is None:
        raise GateError(21, 'incomplete blind commitment: ' + role)
    return raw.strip().lower()


def _normalize_receipt(raw):
    if not isinstance(raw, dict):
        raise GateError(21, 'receipt shape')
    role = _first(raw, 'role')
    if role not in ROLES:
        raise GateError(21, 'receipt role missing or unknown')
    dispatch = _first(raw, 'dispatch_id', 'dispatchId')
    session = _first(raw, 'session_id', 'sessionId', 'sid')
    if not isinstance(dispatch, str) or not dispatch:
        raise GateError(21, 'missing dispatch id: ' + role)
    if not isinstance(session, str) or not session:
        raise GateError(21, 'missing session id: ' + role)
    version = _first(raw, 'version', 'input_v', 'inputV', 'rev')
    if version is None:
        raise GateError(21, 'missing version: ' + role)
    return {
        'role': role,
        'dispatch_id': dispatch,
        'session_id': session,
        'task_id': _first(raw, 'task_id', 'taskId'),
        'version': str(version),
        'committed_at': _timestamp(_first(raw, 'committed_at', 'committedAt',
                                          'submitted_at', 'submittedAt'), role),
        'commitment': _commitment(raw, role),
        'reuse_markers': _reuse_markers(raw),
    }


def _require_authority(record):
    """Refuse an authoritative record with any required field absent.

    Missing fields are rejected outright; they are never skipped, because a
    skipped comparison would let an unverifiable record pass as independent.
    """
    dispatch = record.get('dispatch_id')
    if not record.get('session_id'):
        raise GateError(21, 'authoritative session id missing: ' + str(dispatch))
    if record.get('version') is None:
        raise GateError(21, 'authoritative version missing: ' + str(dispatch))
    if record.get('role') not in ROLES:
        raise GateError(21, 'authoritative role missing: ' + str(dispatch))
    if record.get('task_id') is None or record.get('task_id') == '':
        raise GateError(21, 'authoritative task id missing: ' + str(dispatch))


def verify_triparty_receipts(records, receipts):
    """Verify developer/tester/reviewer independence against read-only authority.

    Rejections use :class:`GateError` code 21 (missing/ambiguous/incomplete) or
    24 (identity reuse, session collision, version drift, blind-order inversion).

    Required receipt fields: ``role``, ``dispatch_id``, ``session_id``,
    ``version``, ``committed_at`` (ISO-8601 or epoch seconds) and
    ``commitment`` (64 hex characters).  ``records`` are authoritative Orca
    records (worker-list rows or normalized records); each record must carry
    ``session_id``, ``version``, ``role`` and ``task_id`` (an absent required
    field is refused, never skipped).  Each receipt's dispatch must match
    exactly one record; the session, version, role and task must agree, and all
    three records must belong to the same task.  Blind submission must strictly
    order developer -> tester -> reviewer.
    """
    normalized_receipts = [_normalize_receipt(raw) for raw in _receipt_list(receipts)]
    if len(normalized_receipts) != 3:
        raise GateError(21, 'exactly three tri-party receipts required')
    by_role = {}
    for receipt in normalized_receipts:
        if receipt['role'] in by_role:
            raise GateError(21, 'duplicate receipt role: ' + receipt['role'])
        by_role[receipt['role']] = receipt
    if set(by_role) != set(ROLES):
        raise GateError(21, 'developer, tester and reviewer receipts required')
    for role in ROLES:
        if by_role[role]['reuse_markers']:
            raise GateError(24, 'receipt reuses a session: %s (%s)'
                            % (role, ','.join(by_role[role]['reuse_markers'])))

    authority = {}
    for raw in _record_list(records):
        record = normalize_worker(raw)
        _require_authority(record)
        if record['reuse_markers']:
            raise GateError(24, 'authoritative record reuses a session: %s (%s)'
                            % (record['dispatch_id'], ','.join(record['reuse_markers'])))
        authority.setdefault(record['dispatch_id'], []).append(record)

    matched = {}
    for role in ROLES:
        receipt = by_role[role]
        candidates = authority.get(receipt['dispatch_id'], [])
        if len(candidates) != 1:
            raise GateError(21, 'authoritative dispatch record missing or ambiguous: ' + role)
        record = candidates[0]
        if record['session_id'] != receipt['session_id']:
            raise GateError(24, 'receipt session differs from authority: ' + role)
        record_role = record.get('role')
        if record_role != role:
            raise GateError(24, 'authoritative role mismatch: ' + role)
        if str(record['version']) != receipt['version']:
            raise GateError(24, 'version mismatch with authority: ' + role)
        if receipt.get('task_id') is not None and str(receipt['task_id']) != str(record['task_id']):
            raise GateError(24, 'receipt task differs from authority: ' + role)
        matched[role] = record

    if len({str(matched[role]['task_id']) for role in ROLES}) != 1:
        raise GateError(24, 'task ownership mismatch across tri-party authority')

    if len({r['dispatch_id'] for r in normalized_receipts}) != 3:
        raise GateError(24, 'dispatch id reused across roles')
    if len({r['session_id'] for r in normalized_receipts}) != 3:
        raise GateError(24, 'session id reused across roles')
    versions = {r['version'] for r in normalized_receipts}
    if len(versions) != 1:
        raise GateError(24, 'version mismatch across roles')

    ordered = sorted(normalized_receipts, key=lambda r: r['committed_at'])
    if len({r['committed_at'] for r in ordered}) != 3:
        raise GateError(24, 'blind submission times are not strictly ordered')
    if tuple(r['role'] for r in ordered) != ROLES:
        raise GateError(24, 'blind submission order must be developer -> tester -> reviewer')

    version = next(iter(versions))
    return {
        'verified': True,
        'version': version,
        'order': [r['role'] for r in ordered],
        'roles': {
            role: {
                'dispatch_id': by_role[role]['dispatch_id'],
                'session_id': by_role[role]['session_id'],
                'commitment': by_role[role]['commitment'],
                'committed_at': by_role[role]['committed_at'],
            } for role in ROLES
        },
        'authority': {
            role: {
                'dispatch_id': matched[role]['dispatch_id'],
                'session_id': matched[role]['session_id'],
                'task_id': matched[role]['task_id'],
            } for role in ROLES
        },
    }