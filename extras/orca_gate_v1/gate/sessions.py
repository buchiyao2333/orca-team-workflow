"""Native-bound session identities with CAS and same-defect quickfix accounting."""
from .types import GateError, Request, canonical, digest
from .store import Store

class Sessions:
    def __init__(self, connection, native):
        self.conn, self.native = connection, native

    def bind(self, raw_receipt, k, expected_rev, defect_id=None):
        work = self.conn.execute('SELECT * FROM work WHERE k=?', (k,)).fetchone()
        if work is None:
            raise GateError(24, 'work absent')
        receipt = self.native.verify(raw_receipt, dict(k=k, role=work['role'], rev=expected_rev, input_v=work['head']))
        key = digest([receipt, defect_id])
        def step(c):
            w = c.execute('SELECT * FROM work WHERE k=?', (k,)).fetchone()
            if w['rev'] != expected_rev or w['held'] or w['failures'] >= 3:
                raise GateError(24, 'session CAS or failure limit')
            if receipt['input_v'] != w['head']:
                raise GateError(24, 'stale session input')
            binding = c.execute('SELECT * FROM binding WHERE sid=?', (receipt['sid'],)).fetchone()
            open_binding = c.execute("SELECT * FROM binding WHERE k=? AND state<>'sealed'", (k,)).fetchone()
            if defect_id is None:
                # Fresh logic work: a fresh native session that never inherits or
                # consumes the original defect's quickfix quota.
                if binding is not None:
                    raise GateError(24, 'new work requires a fresh session')
                if open_binding is not None:
                    if open_binding['state'] != 'idle':
                        raise GateError(21, 'old session busy; no safe exit evidence')
                    c.execute("UPDATE binding SET state='sealed' WHERE sid=?", (open_binding['sid'],))
                c.execute("INSERT INTO binding VALUES(?,?,'busy',?)",
                          (receipt['sid'], k, 'native:' + digest(receipt)))
                c.execute('UPDATE work SET rev=rev+1 WHERE k=? AND rev=?', (k, expected_rev))
                return dict(sid=receipt['sid'], rev=expected_rev + 1, kind='new', repairs=w['repairs'])
            # Same-defect quickfix: the root and defect counters share one quota
            # across old and new session identities.
            defect = c.execute('SELECT * FROM defect WHERE project_id=? AND root_id=? AND defect_id=?',
                               (w['project_id'], w['root_id'], defect_id)).fetchone()
            if defect is None:
                raise GateError(24, 'unknown defect')
            if defect['repairs'] >= 2 or defect['failures'] >= 3 or w['repairs'] >= 2:
                raise GateError(24, 'quickfix repair/failure limit reached')
            if binding is not None:
                if binding['k'] != k or binding['state'] != 'idle':
                    raise GateError(24, 'quickfix session reuse forbidden')
            elif open_binding is not None:
                if open_binding['state'] != 'idle':
                    raise GateError(21, 'old session busy; no safe exit evidence')
                c.execute("UPDATE binding SET state='sealed' WHERE sid=?", (open_binding['sid'],))
            launch = c.execute("SELECT action_id FROM action a WHERE a.k=? AND a.kind='launch' "
                               "AND a.state='CONFIRMED' AND NOT EXISTS "
                               "(SELECT 1 FROM attempt t WHERE t.action_id=a.action_id) "
                               "ORDER BY a.rev DESC LIMIT 1", (k,)).fetchone()
            if launch is None:
                raise GateError(24, 'confirmed launch action required for quickfix binding')
            if binding is None:
                c.execute("INSERT INTO binding VALUES(?,?,'busy',?)",
                          (receipt['sid'], k, 'native:' + digest(receipt)))
            else:
                c.execute("UPDATE binding SET state='busy' WHERE sid=? AND state='idle'", (receipt['sid'],))
            handoff = digest(receipt)
            c.execute("INSERT OR IGNORE INTO fingerprints VALUES(?,'handoff',?)", (handoff, canonical(receipt)))
            c.execute('INSERT INTO attempt VALUES(?,?,?,?,?,?,?,?,?)',
                      (receipt['dispatch_id'], receipt['task_id'], receipt['sid'], k, launch['action_id'],
                       receipt['input_v'], handoff, expected_rev, 'quickfix'))
            c.execute('UPDATE defect SET repairs=repairs+1 WHERE project_id=? AND root_id=? AND defect_id=?',
                      (w['project_id'], w['root_id'], defect_id))
            c.execute('UPDATE work SET repairs=repairs+1,rev=rev+1 WHERE k=? AND rev=?', (k, expected_rev))
            return dict(sid=receipt['sid'], rev=expected_rev + 1, kind='quickfix',
                        repairs=w['repairs'] + 1, defect_repairs=defect['repairs'] + 1)
        return Store(self.conn).transact(Request('session:' + key, key), step)