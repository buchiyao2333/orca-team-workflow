"""Independent durable local target. This is not a native Orca receipt.

Its atomic log contains target effects/usage, not copies of gate ledger receipts.
"""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import asdict
from pathlib import Path
import json
import os
import sqlite3

from .types import AuthoritativeUsage, FrozenRequest, GateError, SendGrant, TargetObservation, canonical, digest
from .transitions import consume_grant

CURRENT = ContextVar('fixture_target')


class FixtureTarget:
    local_fixture = True
    capabilities_ready = True

    def __init__(self, path: Path, *, hide_lookup=False):
        self.path = Path(path).resolve()
        self.hide_lookup = hide_lookup
        # Separate fixture database: the business connection factory never opens this DB.
        self.conn = sqlite3.connect(self.path, autocommit=True)
        self.conn.execute('PRAGMA journal_mode=DELETE')
        self.conn.execute('PRAGMA synchronous=EXTRA')
        self.conn.execute('PRAGMA busy_timeout=5000')
        self.conn.executescript('''
            CREATE TABLE IF NOT EXISTS target_state(id INTEGER PRIMARY KEY CHECK(id=1),version INTEGER NOT NULL) STRICT;
            INSERT OR IGNORE INTO target_state VALUES(1,0);
            CREATE TABLE IF NOT EXISTS effects(action_id TEXT PRIMARY KEY, request_sha TEXT NOT NULL,
                payload TEXT NOT NULL, finality TEXT NOT NULL, version_ref TEXT NOT NULL,
                evidence_ref TEXT NOT NULL, usage_json TEXT NOT NULL, effect_count INTEGER NOT NULL) STRICT;
            CREATE TABLE IF NOT EXISTS sends(seq INTEGER PRIMARY KEY,action_id TEXT NOT NULL) STRICT;
        ''')

    def close(self):
        self.conn.close()

    def apply_on_target(self, frozen: FrozenRequest, grant: SendGrant, *, crash_after_write=False) -> TargetObservation:
        consume_grant(frozen, grant)
        conn = self.conn
        conn.execute('BEGIN IMMEDIATE')
        try:
            conn.execute('INSERT INTO sends(action_id) VALUES(?)', (frozen.action_id,))
            old = conn.execute('SELECT request_sha FROM effects WHERE action_id=?', (frozen.action_id,)).fetchone()
            if old:
                if old[0] != frozen.request_sha:
                    raise GateError(24, 'target key/payload conflict')
            else:
                version = conn.execute('SELECT version FROM target_state WHERE id=1').fetchone()[0]
                success = frozen.expected_version == str(version)
                if success:
                    conn.execute('UPDATE target_state SET version=version+1 WHERE id=1')
                finality = 'CONFIRMED' if success else 'REJECTED_NO_EFFECT'
                usage = tuple(AuthoritativeUsage(c.bucket, c.unit, c.period, min(c.ceiling, 3) if success else 0,
                                                 'fixture-bill:' + frozen.action_id + ':' + c.bucket) for c in frozen.caps)
                evidence = 'fixture-effect:' + digest({'action_id': frozen.action_id,
                                                       'request_sha': frozen.request_sha,
                                                       'payload': frozen.payload, 'version': version + int(success),
                                                       'usage': [asdict(u) for u in usage]})
                conn.execute('INSERT INTO effects VALUES(?,?,?,?,?,?,?,?)',
                             (frozen.action_id, frozen.request_sha, frozen.payload, finality,
                              str(version + int(success)), evidence, canonical([asdict(u) for u in usage]), int(success)))
            conn.execute('COMMIT')
        except BaseException:
            if conn.in_transaction:
                conn.execute('ROLLBACK')
            raise
        if crash_after_write:
            os._exit(91)  # Real process exit after durable target effect; no receipt returned.
        return self.lookup(frozen.action_id, frozen.request_sha)

    def lookup(self, action_id: str, request_sha: str) -> TargetObservation:
        if self.hide_lookup:
            return TargetObservation(action_id, request_sha, 'UNKNOWN', None, None)
        row = self.conn.execute('SELECT * FROM effects WHERE action_id=?', (action_id,)).fetchone()
        if row is None:
            return TargetObservation(action_id, request_sha, 'UNKNOWN', None, None)
        if row[1] != request_sha:
            raise GateError(24, 'target observation request digest mismatch')
        return TargetObservation(row[0], row[1], row[3], row[4], row[5],
                                 tuple(AuthoritativeUsage(**u) for u in json.loads(row[6])))


def apply_on_target(frozen: FrozenRequest, grant: SendGrant) -> TargetObservation:
    return CURRENT.get().apply_on_target(frozen, grant)


def lookup(action_id: str, request_sha: str) -> TargetObservation:
    return CURRENT.get().lookup(action_id, request_sha)
