"""Monotone cumulative scope from trusted immutable events, never diff cancellation."""
from contextvars import ContextVar
import json
import unicodedata
from pathlib import PurePosixPath
from .types import GateError, ScopeSnapshot, Request, canonical, digest
from .store import Store
CURRENT = ContextVar('gate_scope')

def association(conn, delivery_id):
    owner = conn.execute('SELECT project_id FROM scope WHERE scope_id=?', (delivery_id,)).fetchone()
    ids = {delivery_id}
    registry = [list(r) for r in conn.execute('SELECT rr.* FROM release_registry rr JOIN scope s USING(scope_id) WHERE s.project_id=? ORDER BY 1,2,3', (owner[0],))]
    ids.update(r[2] for r in registry)
    links = [list(r) for r in conn.execute("SELECT scope_id,member_id FROM scope_member WHERE member_kind='scope' ORDER BY 1,2")]
    while True:
        before = set(ids)
        for a,b in links:
            if a in ids or b in ids:
                ids.update((a,b))
        if ids == before:
            break
    return dict(members=sorted(ids), links=[r for r in links if r[0] in ids or r[1] in ids], registry=registry)

def path_key(path):
    if path is None:
        return None
    if not isinstance(path, str) or not path or '\\' in path or ':' in path:
        raise GateError(21, 'ambiguous path')
    p = PurePosixPath(path)
    if p.is_absolute() or '..' in p.parts or str(p) != path:
        raise GateError(21, 'outside scope or noncanonical path')
    return unicodedata.normalize('NFC', path).casefold()

def project_merge_tree(entries, repos, present):
    """Recompute the actual proposed merge tree instead of trusting candidate flags.

    ``present`` are the (repo, key) pairs whose new side exists after the change.
    Any structural doubt returns ``False`` so the caller can never downgrade the
    delivery to two roles on an unverified tree.
    """
    if not isinstance(entries, list) or not entries:
        return False, set()
    seen, out, ok = set(), set(), True
    allowed = {'path', 'repo_id', 'sha', 'bytes', 'kind', 'mode'}
    for entry in entries:
        if not isinstance(entry, dict) or 'path' not in entry or set(entry) - allowed:
            ok = False
            continue
        try:
            key = path_key(entry['path'])
        except GateError:
            ok = False
            continue
        repo = entry.get('repo_id')
        if repo is None:
            if len(repos) != 1:
                ok = False
                continue
            repo = next(iter(repos))
        elif repo not in repos:
            ok = False
            continue
        pair = (repo, key)
        if pair in seen:
            ok = False
            continue
        seen.add(pair)
        if entry.get('kind') != 'regular':
            ok = False
        sha = entry.get('sha')
        if not isinstance(sha, str) or len(sha) != 64 or any(c not in '0123456789abcdef' for c in sha):
            ok = False
        if type(entry.get('bytes')) is not int or entry['bytes'] < 0:
            ok = False
        if type(entry.get('mode')) is not int or entry['mode'] < 0:
            ok = False
        out.add(pair)
    if not set(present) <= seen:
        ok = False
    return ok, out

def summarize(events, candidate=None):
    unique = {}
    for event in events:
        key = (event['repo_id'], event['event_id'])
        sha = digest(event)
        if key in unique and unique[key][0] != sha:
            raise GateError(24, 'same source event different content')
        unique[key] = (sha, event)
    paths, sensitive, edges, reverse, spelling = set(), set(), [], [], {}
    adds = deletes = 0
    incomplete = False
    renamed = False
    present, repos = set(), set()
    for _, e in sorted(unique.values(), key=lambda x: x[0]):
        repo = e['repo_id']
        repos.add(repo)
        sides = []
        flags = e.get('flags', {})
        for side in ('a_path', 'b_path'):
            raw = e.get(side)
            key = path_key(raw)
            if key is not None:
                pair = (repo, key)
                if pair in spelling and spelling[pair] != raw:
                    incomplete = True
                spelling[pair] = raw
                paths.add(pair)
                sides.append(pair)
                if side == 'b_path':
                    present.add(pair)
                if flags.get('sensitive') or any(x in key for x in ('config', 'policy', 'rules', 'secret')) or not key.endswith(('.md', '.txt', '.rst')):
                    sensitive.add(pair)
        if len(sides) == 2:
            edges.append((sides[0], sides[1]))
            if flags.get('rename'):
                # A rename itself forces three-party review with both endpoints kept.
                renamed = True
                edges.append((sides[1], sides[0]))
        elif flags.get('rename'):
            renamed = True
            incomplete = True
        for caller, dependency in flags.get('dependencies_old', []) + flags.get('dependencies_new', []):
            reverse.append(((repo, path_key(dependency)), (repo, path_key(caller))))
        for name in ('adds', 'deletes'):
            n = e.get(name)
            if type(n) is not int or n < 0:
                incomplete = True
            elif name == 'adds':
                adds += n
            else:
                deletes += n
        incomplete |= any(flags.get(x, False) for x in
                          ('history_missing', 'ambiguous', 'submodule_unknown', 'symlink', 'untracked'))
    merge_tree = candidate.get('merge_tree') if isinstance(candidate, dict) else None
    tree_verified = False
    if merge_tree is not None:
        tree_verified, tree_paths = project_merge_tree(merge_tree, repos, present)
        for pair in tree_paths:
            paths.add(pair)
            if any(x in pair[1] for x in ('config', 'policy', 'rules', 'secret')) or not pair[1].endswith(('.md', '.txt', '.rst')):
                sensitive.add(pair)
    touched = set(paths)
    while True:
        old = (len(touched), len(sensitive))
        for a, b in edges + reverse:
            if a in touched:
                touched.add(b)
                if not b[1].endswith(('.md', '.txt', '.rst')):
                    sensitive.add(b)
            if a in sensitive:
                sensitive.add(b)
        if old == (len(touched), len(sensitive)):
            break
    if candidate is None or not candidate.get('history_complete', False):
        incomplete = True
    # Two roles are allowed only for a low-risk delivery whose actual proposed
    # merge tree was independently recomputed; a rename, sensitive path, bigger
    # scope, incomplete history or any unverified tree always requires three.
    three = (incomplete or renamed or not tree_verified or bool(sensitive)
             or len(touched) > 3 or adds + deletes > 120)
    if candidate and candidate.get('logic', False):
        three = True
    return dict(paths=sorted([list(x) for x in touched]), adds=adds, deletes=deletes,
                sensitive=sorted([list(x) for x in sensitive]), incomplete=bool(incomplete),
                renamed=bool(renamed), tree_verified=bool(tree_verified),
                required_roles=['developer', 'tester', 'reviewer'] if three else ['developer', 'reviewer'],
                event_shas=sorted(sha for sha, _ in unique.values()))

class Scope:
    def __init__(self, connection):
        self.conn = connection

    def add_events(self, scope_id, events):
        # Trusted collector API; deliberately not exposed as a CLI authorization route.
        events = tuple(events)
        for event in events:
            path_key(event.get('a_path')); path_key(event.get('b_path'))
        key = digest([scope_id, events])
        def step(c):
            changed = False
            for e in events:
                sha = digest(e)
                old = c.execute('SELECT event_sha FROM cumulative_changes WHERE scope_id=? AND event_id=?',
                                (scope_id, e['event_id'])).fetchone()
                if old:
                    if old[0] != sha:
                        raise GateError(24, 'source event conflict')
                    continue
                changed = True
                c.execute('INSERT INTO cumulative_changes VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                          (scope_id, e['event_id'], sha, e['repo_id'], e['source_ref'],
                           e.get('a_path'), e.get('b_path'), path_key(e.get('a_path')), path_key(e.get('b_path')),
                           e.get('adds'), e.get('deletes'), canonical(e.get('flags', {}))))
            if changed:
                row=c.execute('SELECT revision FROM scope WHERE scope_id=?',(scope_id,)).fetchone()
                marker={'invalidated':True,'scope_id':scope_id,'revision':row[0]+1}
                sha=digest(marker)
                c.execute("INSERT OR IGNORE INTO fingerprints VALUES(?,'scope',?)",(sha,canonical(marker)))
                c.execute('UPDATE scope SET revision=revision+1,snapshot_sha=? WHERE scope_id=?',(sha,scope_id))
            return {}
        return Store(self.conn).transact(Request('scope-events:' + key, key), step)

    def snapshot(self, delivery_id, release_ids, proposed_sha):
        ids = {delivery_id, *release_ids}
        owner=self.conn.execute('SELECT project_id FROM scope WHERE scope_id=?',(delivery_id,)).fetchone()
        if owner is None:
            raise GateError(21,'missing delivery')
        ids.update(r[0] for r in self.conn.execute('SELECT rr.scope_id FROM release_registry rr JOIN scope s USING(scope_id) WHERE s.project_id=?',(owner[0],)))
        release_ids=tuple(sorted(ids-{delivery_id}))
        changed = True
        while changed:
            changed = False
            for r in self.conn.execute("SELECT scope_id,member_id FROM scope_member WHERE member_kind='scope'"):
                if r[0] in ids or r[1] in ids:
                    before = len(ids); ids.update(r); changed |= len(ids) != before
        rows = [self.conn.execute('SELECT * FROM scope WHERE scope_id=?', (x,)).fetchone() for x in sorted(ids)]
        if any(r is None for r in rows) or len({r['project_id'] for r in rows}) != 1:
            raise GateError(21, 'scope registry incomplete')
        candidate = self.conn.execute("SELECT manifest_json FROM fingerprints WHERE sha=? AND kind='content'", (proposed_sha,)).fetchone()
        candidate = json.loads(candidate[0]) if candidate else None
        events = []
        for scope_id in sorted(ids):
            for row in self.conn.execute('SELECT * FROM cumulative_changes WHERE scope_id=?', (scope_id,)):
                e = {k: row[k] for k in ('event_id', 'repo_id', 'source_ref', 'a_path', 'b_path', 'adds', 'deletes')}
                e['flags'] = json.loads(row['flags_json'])
                events.append(e)
        body = summarize(events, candidate)
        roles = set(body['required_roles'])
        for record in self.conn.execute("SELECT manifest_json FROM fingerprints WHERE kind='scope'"):
            history = json.loads(record[0])
            if history.get('delivery_id') in ids:
                roles.update(history.get('required_roles', []))
        body['required_roles'] = [r for r in ('developer','tester','reviewer') if r in roles]
        body['association'] = association(self.conn, delivery_id)
        body['member_heads'] = {r['scope_id']:r['head_sha'] for r in rows if r['scope_id'] != delivery_id}
        body['member_snapshots'] = {r['scope_id']:r['snapshot_sha'] for r in rows if r['scope_id'] != delivery_id}
        body.update(delivery_id=delivery_id, release_ids=sorted(release_ids), proposed_sha=proposed_sha,
                    scope_revisions={r['scope_id']:r['revision'] for r in rows})
        sha = digest(body)
        key = digest([body, [r['revision'] for r in rows]])
        def step(c):
            if association(c, delivery_id) != body['association']:
                raise GateError(24, 'scope association changed')
            for row in rows:
                current = c.execute('SELECT revision FROM scope WHERE scope_id=?', (row['scope_id'],)).fetchone()[0]
                if current != row['revision']:
                    raise GateError(24, 'scope revision conflict')
            c.execute("INSERT OR IGNORE INTO fingerprints VALUES(?,'scope',?)", (sha, canonical(body)))
            c.execute('UPDATE scope SET snapshot_sha=?,head_sha=? WHERE scope_id=? AND revision=?',
                      (sha, proposed_sha, delivery_id, rows[[r['scope_id'] for r in rows].index(delivery_id)]['revision']))
            return {}
        Store(self.conn).transact(Request('scope-snapshot:' + key, key), step)
        return ScopeSnapshot(delivery_id, tuple(sorted(release_ids)), proposed_sha,
                             next(r['revision'] for r in rows if r['scope_id'] == delivery_id), sha)

def snapshot(delivery_id, release_ids, proposed_sha):
    return CURRENT.get().snapshot(delivery_id, release_ids, proposed_sha)

def assert_current_freeze(conn, delivery_id, frozen_sha):
    row=conn.execute('SELECT * FROM scope WHERE scope_id=?',(delivery_id,)).fetchone()
    if row is None or row['snapshot_sha'] != frozen_sha:
        raise GateError(24,'scope snapshot invalidated')
    record=conn.execute('SELECT manifest_json FROM fingerprints WHERE sha=?',(frozen_sha,)).fetchone()
    body=json.loads(record[0]) if record else {}
    if body.get('invalidated'):
        raise GateError(24,'scope recollection pending')
    live = association(conn, delivery_id)
    if body.get('association') is not None and body['association'] != live:
        raise GateError(24, 'scope association changed')
    required={delivery_id}
    required.update(live['members'])
    required.update(r[0] for r in conn.execute('SELECT rr.scope_id FROM release_registry rr JOIN scope s USING(scope_id) WHERE s.project_id=?',(row['project_id'],)))
    vector=body.get('scope_revisions')
    # Step3.0 fixtures have revision zero and no release windows.
    if vector is None:
        if row['revision'] != 0 or required != {delivery_id}:
            raise GateError(24,'missing cumulative revision binding')
        return
    if not required <= set(vector):
        raise GateError(24,'release registry changed')
    for scope_id,revision in vector.items():
        current=conn.execute('SELECT revision FROM scope WHERE scope_id=?',(scope_id,)).fetchone()
        if current is None or current[0] != revision:
            raise GateError(24,'release or delivery scope changed')
    for member, head in body.get('member_heads', {}).items():
        current = conn.execute('SELECT head_sha FROM scope WHERE scope_id=?', (member,)).fetchone()
        if current is None or current[0] != head:
            raise GateError(24, 'member content changed')
    for member, sha in body.get('member_snapshots', {}).items():
        current = conn.execute('SELECT snapshot_sha FROM scope WHERE scope_id=?', (member,)).fetchone()
        if current is None or current[0] != sha:
            raise GateError(24, 'member snapshot changed')
