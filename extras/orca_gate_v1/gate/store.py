"""Only local SQL belongs inside a retried transaction; never target calls."""
from __future__ import annotations

from contextvars import ContextVar
import json
import random
import sqlite3
import time

from .types import CommittedResult, GateError, Request, LocalTransition, canonical

CURRENT = ContextVar('gate_store')
ACTIVE_REQUEST = ContextVar('gate_active_request', default=None)


class Store:
    def __init__(self, connection):
        self.connection = connection

    def transact(self, req: Request, step: LocalTransition, revalidate=None) -> CommittedResult:
        conn = self.connection
        start = time.monotonic()
        for attempt in range(3):
            started = False
            try:
                conn.execute('BEGIN IMMEDIATE')
                started = True
                previous = conn.execute('SELECT * FROM requests WHERE request_id=?', (req.request_id,)).fetchone()
                if previous:
                    if previous['request_sha'] != req.request_sha:
                        raise GateError(24, 'request ID reused with different content')
                    if revalidate is not None:
                        revalidate(conn)
                    value = json.loads(previous['result_json'])
                else:
                    ctx_handle = ACTIVE_REQUEST.set(req.request_id)
                    try:
                        value = step(conn)
                    finally:
                        ACTIVE_REQUEST.reset(ctx_handle)
                    conn.execute('INSERT INTO requests VALUES(?,?,?)',
                                 (req.request_id, req.request_sha, canonical(value)))
                seq = conn.execute('SELECT COALESCE(MAX(seq),0) FROM ledger_events').fetchone()[0]
                conn.execute('COMMIT')
                return CommittedResult(value, value.get('rev', 0), seq, previous is not None)
            except BaseException as exc:
                try:
                    if started and conn.in_transaction:
                        conn.rollback()
                    if started and conn.in_transaction:
                        raise RuntimeError('rollback not confirmed')
                except BaseException as rollback_error:
                    conn.close()
                    raise GateError(26, 'rollback uncertain; connection quarantined') from rollback_error
                busy = (isinstance(exc, sqlite3.OperationalError)
                        and getattr(exc, 'sqlite_errorcode', None) == sqlite3.SQLITE_BUSY
                        and str(exc) == 'database is locked')
                if not busy:
                    if isinstance(exc, sqlite3.Error):
                        code = 24 if isinstance(exc, sqlite3.IntegrityError) else 26
                        raise GateError(code, str(exc)) from exc
                    raise
                if attempt == 2 or 16 - (time.monotonic() - start) < 5:
                    raise GateError(23, 'bounded SQLite busy retries exhausted') from exc
                time.sleep(random.uniform(0, min(250, 25 * 2 ** attempt)) / 1000)


def transact(req: Request, step: LocalTransition) -> CommittedResult:
    return CURRENT.get().transact(req, step)
