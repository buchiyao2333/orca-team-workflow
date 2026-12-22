"""External monotone recovery anchor. Store outside the business DB and protect it."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time

def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)

def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()

class RecoveryViolation(RuntimeError):
    code = exit_code = 24

class ExternalHighWaterMark:
    def __init__(self, path):
        self.path = Path(path)

    def read(self):
        if not self.path.exists():
            return []
        try:
            records = json.loads(self.path.read_text(encoding='utf-8'))
            previous = '0' * 64
            last = None
            for record in records:
                body = dict(record)
                sha = body.pop('sha')
                if body['prev_sha'] != previous or digest(body) != sha:
                    raise ValueError('anchor chain invalid')
                if last and (body['db_id'] != last['db_id'] or body['event_seq'] <= last['event_seq']):
                    raise ValueError('nonmonotone anchor')
                last, previous = body, sha
            if not records:
                raise ValueError('empty anchor')
            return records
        except Exception as exc:
            raise RecoveryViolation('external high water mark invalid') from exc

    def advance(self, db_id, event_seq, chain_head_sha, *, initialize=False):
        # Exclusive writer lease; stale leases fail closed for operator recovery.
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock = self.path.with_name(self.path.name + '.lock')
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError as exc:
            raise RecoveryViolation('external anchor writer already active') from exc
        try:
            return self._advance(db_id, event_seq, chain_head_sha, initialize=initialize)
        finally:
            os.close(fd)
            lock.unlink()

    def _advance(self, db_id, event_seq, chain_head_sha, *, initialize=False):
        records = self.read()
        if initialize and records:
            raise RecoveryViolation("external anchor already exists")
        if not initialize and not records:
            raise RecoveryViolation("external anchor missing")
        if records:
            old = records[-1]
            if old['db_id'] != db_id or event_seq < old['event_seq']:
                raise RecoveryViolation('database identity/sequence rollback')
            if event_seq == old['event_seq']:
                if old['chain_head_sha'] != chain_head_sha:
                    raise RecoveryViolation('same-sequence fork')
                return old
        body = dict(db_id=db_id, event_seq=event_seq, chain_head_sha=chain_head_sha,
                    updated_at=time.time_ns(), prev_sha=records[-1]['sha'] if records else '0' * 64)
        body['sha'] = digest(body)
        records.append(body)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=self.path.parent, prefix='.hwm-')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
                stream.write(canonical(records) + '\n')
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
        finally:
            if os.path.exists(name):
                os.unlink(name)
        return body

def initialize_anchor(conn, hwm_path):
    """Explicit first provisioning; refuses an existing external anchor."""
    return _verify(conn, hwm_path, initialize=True)

def verify_recovery(conn, hwm_path):
    """Recovery never provisions a missing external anchor."""
    return _verify(conn, hwm_path)

def _verify(conn, hwm_path, *, initialize=False):
    cur = None
    started_tx = False
    try:
        if conn.in_transaction:
            raise RecoveryViolation('recovery requires an idle connection')
        conn.execute('BEGIN IMMEDIATE')
        started_tx = True
        if [r[0] for r in conn.execute('PRAGMA integrity_check')] != ['ok']:
            raise RecoveryViolation('database integrity failure')
        if conn.execute('PRAGMA foreign_key_check').fetchone():
            raise RecoveryViolation('foreign key violation')
        identity = conn.execute('SELECT db_id FROM meta WHERE singleton=1').fetchone()[0]
        cur = conn.execute('SELECT * FROM ledger_events ORDER BY seq')
        names = [d[0] for d in cur.description]
        previous, seq = '0' * 64, 0
        anchor = ExternalHighWaterMark(hwm_path)
        records = anchor.read()
        if initialize and records:
            raise RecoveryViolation("external anchor already exists")
        if not initialize and not records:
            raise RecoveryViolation("external anchor missing")
        old = records[-1] if records else None
        matched = old is None or old['event_seq'] == 0 and old['chain_head_sha'] == previous
        for row in cur:
            body = dict(zip(names, row))
            sha = body.pop('sha')
            if body['seq'] != seq + 1 or body['prev_sha'] != previous or digest(body) != sha:
                raise RecoveryViolation('event chain discontinuity')
            seq, previous = body['seq'], sha
            if old and seq == old['event_seq']:
                matched = previous == old['chain_head_sha']
        if old and (identity != old['db_id'] or seq < old['event_seq'] or not matched):
            raise RecoveryViolation('rollback/truncation/fork detected')
        result = anchor.advance(identity, seq, previous, initialize=initialize)
        conn.rollback()
        return result
    except Exception as exc:
        if started_tx and conn.in_transaction:
            conn.rollback()
        if isinstance(exc, RecoveryViolation):
            raise
        raise RecoveryViolation('recovery refused: ' + str(exc)) from exc

    finally:
        if cur is not None:
            cur.close()
