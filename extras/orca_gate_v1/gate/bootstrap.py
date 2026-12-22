"""Checked connection factory for the isolated local fixture only.

Production initialization, launchers and external trust anchors remain HOLD.
Existing WAL databases are refused before any attempt to change journal mode.
The public build keeps the standard library only; the local full package's
interpreter, SQLite build and scientific-library fingerprint locks are not
shipped here.
"""
from __future__ import annotations

from pathlib import Path
import hashlib
import json
import sqlite3
import struct
import sys

from .types import ApprovedProfile, GateError, digest

ROOT = Path(__file__).resolve().parents[1]


def _runtime(profile):
    """Only the local fixture mode is reachable; production stays disabled."""
    lock = json.loads((ROOT / 'contracts/env.lock.json').read_text(encoding='utf-8'))
    if not isinstance(lock, dict) or lock.get('production_enabled') is not False:
        raise GateError(20, 'production must stay disabled')
    if profile.mode != 'local_fixture':
        raise GateError(20, 'production launcher and trusted anchors unavailable')
    if sys.implementation.name != 'cpython' or struct.calcsize('P') != 8:
        raise GateError(20, '64-bit CPython required')
    return lock


def _connect(path: Path, read_only: bool, create: bool):
    return sqlite3.connect(path.as_uri() + '?mode=' + ('ro' if read_only else 'rwc' if create else 'rw'),
                           uri=True, autocommit=True)


def _configure(conn, read_only):
    if conn.execute('PRAGMA main.journal_mode').fetchone()[0].lower() != 'delete':
        raise GateError(20, 'journal_mode must already be DELETE; no WAL conversion')
    for statement in ('PRAGMA synchronous=EXTRA', 'PRAGMA busy_timeout=5000', 'PRAGMA foreign_keys=ON'):
        conn.execute(statement)
    for pragma, expected in (('main.journal_mode', 'delete'), ('main.synchronous', 3),
                             ('busy_timeout', 5000), ('foreign_keys', 1)):
        if conn.execute('PRAGMA ' + pragma).fetchone()[0] != expected:
            raise GateError(20, f'connection guard readback failed: {pragma}')
    if read_only:
        conn.execute('PRAGMA query_only=ON')


def _recover_checked(conn, ddl):
    """Local fixture consistency, not proof against rollback without an external anchor."""
    expected = sqlite3.connect(':memory:', autocommit=True)
    try:
        expected.executescript(ddl)
        schema_query = "SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name"
        if [tuple(r) for r in conn.execute(schema_query)] != expected.execute(schema_query).fetchall():
            raise GateError(26, 'materialized schema differs from frozen DDL')
    finally:
        expected.close()
    previous = '0' * 64
    next_seq = 1
    states = {}
    revisions = {}
    for event in conn.execute('SELECT * FROM ledger_events ORDER BY seq'):
        body = dict(event)
        sha = body.pop('sha')
        if body['seq'] != next_seq or body['prev_sha'] != previous or digest(body) != sha:
            raise GateError(26, 'event chain discontinuity')
        previous, next_seq = sha, next_seq + 1
        action_id = event['action_id']
        kind = event['event_type']
        payload = json.loads(event['payload_json'])
        if kind == 'PREPARED':
            if action_id in states:
                raise GateError(26, 'duplicate prepare history')
            states[action_id], revisions[action_id] = 'PREPARED', 0
        elif kind in ('CLAIMED', 'UNKNOWN', 'TERMINAL'):
            prior = states.get(action_id)
            state = 'IN_FLIGHT' if kind == 'CLAIMED' else 'UNKNOWN' if kind == 'UNKNOWN' else payload['finality']
            legal = ((prior == 'PREPARED' and state == 'IN_FLIGHT')
                     or (prior == 'IN_FLIGHT' and state in ('UNKNOWN', 'CONFIRMED', 'REJECTED_NO_EFFECT'))
                     or (prior == 'UNKNOWN' and state in ('CONFIRMED', 'REJECTED_NO_EFFECT')))
            if not legal:
                raise GateError(26, 'invalid replayed state edge')
            states[action_id] = state
            revisions[action_id] += 1
    actions = conn.execute('SELECT action_id,state,rev FROM action').fetchall()
    if len(actions) != len(states) or any(states.get(r[0]) != r[1] or revisions.get(r[0]) != r[2] for r in actions):
        raise GateError(26, 'action materialization differs from event replay')
    for budget in conn.execute('SELECT * FROM budget'):
        actual, reserved = conn.execute('SELECT COALESCE(SUM(actual),0),COALESCE(SUM(CASE WHEN actual IS NULL THEN cap ELSE 0 END),0) '
                                        'FROM reservations WHERE budget_id=?', (budget['budget_id'],)).fetchone()
        if actual != budget['spent'] or reserved != budget['reserved']:
            raise GateError(26, 'budget conservation mismatch')
    if conn.execute('SELECT 1 FROM action a LEFT JOIN consumed_nonce n USING(action_id) WHERE n.action_id IS NULL').fetchone():
        raise GateError(26, 'action missing consumed nonce')


def open_checked(profile: ApprovedProfile, read_only: bool) -> sqlite3.Connection:
    conn = None
    try:
        _runtime(profile)  # Environment checks precede any business DB open.
        path = Path(profile.db_path)
        if (not path.is_absolute() or path != path.resolve() or str(path).startswith('\\\\')
                or path.is_symlink() or path.is_junction()
                or any(p.is_symlink() or p.is_junction() for p in path.parents)):
            raise GateError(20, 'database must have a unique local absolute path')
        if any(Path(str(path) + suffix).exists() for suffix in ('-wal', '-shm')):
            raise GateError(20, 'WAL/SHM remnants: preserve and stop')
        create = profile.initialize and not path.exists() and not read_only
        if create and Path(str(path) + '-journal').exists():
            raise GateError(20, 'new database has residual journal')
        conn = _connect(path, read_only, create)
        conn.row_factory = sqlite3.Row
        if create:
            if conn.execute('PRAGMA journal_mode=DELETE').fetchone()[0] != 'delete':
                raise GateError(20, 'new database DELETE initialization failed')
        _configure(conn, read_only)
        ddl = (ROOT / 'gate/schema.sql').read_text(encoding='utf-8')
        ddl_sha = hashlib.sha256(ddl.encode()).hexdigest()
        if create:
            try:
                conn.executescript('BEGIN IMMEDIATE;\n' + ddl)
                conn.execute('INSERT INTO meta VALUES(1,?,?)', (profile.db_id, ddl_sha))
                conn.execute('COMMIT')
            except BaseException:
                if conn.in_transaction:
                    conn.execute('ROLLBACK')
                raise
        if (conn.execute('PRAGMA application_id').fetchone()[0] != 1330791233
                or conn.execute('PRAGMA user_version').fetchone()[0] != 1):
            raise GateError(20, 'database application/schema identity mismatch')
        identity = conn.execute('SELECT db_id,ddl_sha FROM meta WHERE singleton=1').fetchone()
        if identity is None or tuple(identity) != (profile.db_id, ddl_sha):
            raise GateError(20, 'database ID/DDL fingerprint mismatch')
        if ([r[0] for r in conn.execute('PRAGMA integrity_check')] != ['ok']
                or conn.execute('PRAGMA foreign_key_check').fetchall()):
            raise GateError(26, 'database integrity check failed')
        _recover_checked(conn, ddl)
        # Refuse side-door SQL through this factory after initialization.
        conn.set_authorizer(lambda op, a, b, db, src: sqlite3.SQLITE_DENY if op in
                            (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH) else sqlite3.SQLITE_OK)
        return conn
    except BaseException as exc:
        if conn is not None:
            conn.close()
        if isinstance(exc, GateError):
            raise
        raise GateError(20, f'checked open failed: {type(exc).__name__}') from exc
