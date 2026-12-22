"""Boundary #4: native, read-only Git collector for cross-repo release windows.

Only ``git log``/``git rev-parse``-style queries are issued; no command writes a
repository.  Collected changes become the canonical scope event shape consumed
by :mod:`gate.scope`, including renames, copies, deletions, shallow-history and
case-collision evidence.
"""
from __future__ import annotations

from pathlib import Path
import shutil
import subprocess

from .types import GateError

_HEADER = b'\x01'
_UNIT = '\x1f'
_LOG_FORMAT = '%x01%H%x1f%ct%x1f%P%x1f%s'
_TIMEOUT_RC = 124


def _result(rc, out=b'', err=b''):
    return subprocess.CompletedProcess([], rc, out, err)


def _git(repo, args, timeout=120):
    executable = shutil.which('git') or 'git'
    command = [executable, '-C', str(repo)] + list(args)
    try:
        return subprocess.run(command, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return _result(_TIMEOUT_RC, b'', b'git timed out')
    except OSError as exc:
        raise GateError(21, 'git is unavailable: ' + type(exc).__name__) from exc


def _valid_path(path):
    if not isinstance(path, str) or not path:
        return False
    if path.startswith('/') or '\\' in path or ':' in path:
        return False
    return all(part not in ('', '.', '..') for part in path.split('/'))


def _event(repo_id, sha, index, a_path, b_path, adds, deletes, flags):
    return {
        'event_id': '%s:%d' % (sha, index),
        'repo_id': repo_id,
        'source_ref': 'git:%s@%s' % (repo_id, sha),
        'a_path': a_path,
        'b_path': b_path,
        'adds': adds,
        'deletes': deletes,
        'flags': dict(flags),
    }


def _parse_count(raw):
    """Return a line count, or ``None`` for binary/unknown ``-`` fields."""
    if raw == b'-':
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


def _parse_numstat(payload):
    """Parse ``git log --numstat -z`` into ``{(sha, post_path): (adds, deletes)}``.

    Rename/copy entries carry an empty path followed by the old and new path
    tokens; the counts are keyed on the post-image path so they join the
    ``--name-status`` events.  ``None`` counts mark binary or unknown data.
    """
    counts, warnings = {}, []
    incomplete = False
    sha = None
    tokens = payload.split(b'\x00')
    i = 0
    while i < len(tokens):
        token = tokens[i].lstrip(b'\n')
        i += 1
        if not token:
            continue
        if token.startswith(_HEADER):
            header = token[1:].split(_UNIT.encode())
            if len(header) != 4:
                warnings.append('malformed numstat header')
                incomplete = True
                sha = None
                continue
            sha = header[0].decode('utf-8', 'surrogateescape')
            continue
        if sha is None:
            warnings.append('numstat entry without a commit')
            incomplete = True
            continue
        parts = token.split(b'\t', 2)
        if len(parts) != 3:
            warnings.append('malformed numstat entry')
            incomplete = True
            continue
        adds, deletes = _parse_count(parts[0]), _parse_count(parts[1])
        path = parts[2]
        if not path:
            if i + 1 >= len(tokens):
                warnings.append('truncated rename numstat entry')
                incomplete = True
                break
            path = tokens[i + 1]
            i += 2
        counts[(sha, path.decode('utf-8', 'surrogateescape'))] = (adds, deletes)
    return counts, warnings, incomplete


def _parse_log(payload, repo_id, shallow, counts=None):
    commits, events, warnings = [], [], []
    incomplete = bool(shallow)
    tokens = payload.split(b'\x00')
    commit = None
    index = 0
    i = 0
    while i < len(tokens):
        token = tokens[i]
        i += 1
        if token.startswith(_HEADER):
            header = token[1:].split(_UNIT.encode())
            if len(header) != 4:
                incomplete = True
                warnings.append('malformed commit header')
                commit = None
                continue
            sha = header[0].decode('utf-8', 'surrogateescape')
            parents = header[2].decode('utf-8', 'surrogateescape').split()
            subject = header[3].decode('utf-8', 'surrogateescape')
            try:
                seconds = int(header[1])
            except ValueError:
                seconds = 0
                incomplete = True
                warnings.append('invalid commit time')
            commit = {'sha': sha, 'committed_ms': seconds * 1000,
                      'parents': [p for p in parents if p], 'subject': subject}
            commits.append(commit)
            index = 0
            continue
        status = token.lstrip(b'\n').decode('utf-8', 'surrogateescape')
        if not status:
            continue
        if commit is None:
            incomplete = True
            warnings.append('change entry without a commit')
            continue
        letter = status[0]
        event = None
        try:
            if letter in ('R', 'C'):
                old = tokens[i].decode('utf-8', 'surrogateescape')
                new = tokens[i + 1].decode('utf-8', 'surrogateescape')
                i += 2
                flags = {'rename': True} if letter == 'R' else {'copy': True}
                event = _event(repo_id, commit['sha'], index, old, new, 0, 0, flags)
            elif letter == 'D':
                old = tokens[i].decode('utf-8', 'surrogateescape')
                i += 1
                event = _event(repo_id, commit['sha'], index, old, None, 0, 1, {})
            elif letter in ('A', 'M', 'T'):
                new = tokens[i].decode('utf-8', 'surrogateescape')
                i += 1
                a_path = None if letter == 'A' else new
                adds = 1 if letter == 'A' else 0
                event = _event(repo_id, commit['sha'], index, a_path, new, adds, 0, {})
            elif letter in ('U', 'X', 'B'):
                new = tokens[i].decode('utf-8', 'surrogateescape')
                i += 1
                event = _event(repo_id, commit['sha'], index, new, None, 0, 0, {'ambiguous': True})
                incomplete = True
                warnings.append('unmerged or unknown status: ' + letter)
            else:
                if i < len(tokens) and tokens[i] and not tokens[i].startswith(_HEADER):
                    i += 1
                incomplete = True
                warnings.append('unknown status: ' + letter)
                continue
        except IndexError:
            incomplete = True
            warnings.append('truncated change entry')
            break
        if event is None:
            continue
        index += 1
        sides = [p for p in (event['a_path'], event['b_path']) if p is not None]
        if any(not _valid_path(p) for p in sides):
            incomplete = True
            warnings.append('noncanonical git path')
            continue
        if shallow:
            event['flags']['history_missing'] = True
        post = event['b_path'] if event['b_path'] is not None else event['a_path']
        if counts is None:
            event['adds'], event['deletes'] = 0, 0
        else:
            counted = counts.get((commit['sha'], post))
            if counted is None:
                event['adds'], event['deletes'] = 0, 0
                incomplete = True
                warnings.append('missing numstat line counts: ' + str(post))
            else:
                adds, deletes = counted
                if adds is None or deletes is None:
                    event['adds'], event['deletes'] = 0, 0
                    event['flags']['ambiguous'] = True
                    incomplete = True
                    warnings.append('binary or unknown numstat counts: ' + str(post))
                else:
                    event['adds'], event['deletes'] = adds, deletes
        events.append(event)
    return commits, events, incomplete, warnings


def collect_repo(repo_path, repo_id, ref='HEAD', since=None, until=None,
                 watermark=None, timeout=120):
    """Collect real commits and name-status changes from one Git repository.

    ``watermark`` is an exclusive commit/revision: only commits reachable from
    ``ref`` but not from the watermark are returned.  ``since``/``until`` are
    passed to ``git log`` as a native time window.  A shallow repository, a
    failed log or an unmerged/unknown status yields ``incomplete=True``.
    """
    if not isinstance(repo_id, str) or not repo_id:
        raise GateError(21, 'repository id missing')
    path = Path(repo_path)
    if not path.is_absolute():
        path = path.resolve()
    if not path.is_dir():
        raise GateError(21, 'repository path missing: %s' % path)
    inside = _git(path, ['rev-parse', '--is-inside-work-tree'], timeout)
    if inside.returncode != 0 or inside.stdout.strip() != b'true':
        raise GateError(21, 'not a git work tree: %s' % path)
    head = _git(path, ['rev-parse', '--verify', '%s^{commit}' % ref], timeout)
    if head.returncode != 0:
        raise GateError(21, 'unknown git ref: %s' % ref)
    head_sha = head.stdout.decode('ascii', 'replace').strip()
    shallow_out = _git(path, ['rev-parse', '--is-shallow-repository'], timeout)
    shallow = shallow_out.stdout.strip() == b'true'

    # ``-m --first-parent`` shows every merge commit once, diffed against its
    # first parent, so the branch's real changes are captured by the merge
    # commit itself instead of being traversed (and double counted) again.
    window = ['log', ref]
    if watermark:
        window += ['--not', watermark]
    window += ['-m', '--first-parent', '-M', '-C', '--find-copies-harder',
               '-z', '--format=' + _LOG_FORMAT]
    if since:
        window.append('--since=' + since)
    if until:
        window.append('--until=' + until)
    proc = _git(path, window + ['--name-status'], timeout)

    base = {'repo_id': repo_id, 'path': str(path), 'ref': ref, 'head': head_sha,
            'shallow': shallow, 'watermark': watermark, 'since': since, 'until': until}
    if proc.returncode != 0:
        return dict(base, commits=[], events=[], incomplete=True,
                    warnings=['git log failed: ' + proc.stderr.decode('utf-8', 'replace')[:300]])
    counts = None
    stat_warnings = []
    stat = _git(path, window + ['--numstat'], timeout)
    if stat.returncode != 0:
        stat_incomplete = True
        stat_warnings = ['git numstat failed: '
                         + stat.stderr.decode('utf-8', 'replace')[:300]]
    else:
        counts, stat_warnings, stat_incomplete = _parse_numstat(stat.stdout)
        stat_warnings = stat_warnings[:20]
    commits, events, incomplete, warnings = _parse_log(proc.stdout, repo_id, shallow, counts)
    if stat_incomplete:
        incomplete = True
    warnings = warnings + stat_warnings
    return dict(base, commits=commits, events=events,
                incomplete=bool(incomplete), warnings=warnings)


def collect_repositories(specs, timeout=120):
    """Collect several repositories and flag cross-repo case collisions."""
    if not isinstance(specs, (list, tuple)) or not specs:
        raise GateError(21, 'repository specs required')
    repos, events = [], []
    seen_ids = set()
    for spec in specs:
        if not isinstance(spec, dict):
            raise GateError(21, 'repository spec shape')
        repo_id = spec.get('repo_id')
        if not isinstance(repo_id, str) or not repo_id or repo_id in seen_ids:
            raise GateError(21, 'repository id missing or duplicated')
        seen_ids.add(repo_id)
        repos.append(collect_repo(spec.get('path'), repo_id,
                                  ref=spec.get('ref', 'HEAD'),
                                  since=spec.get('since'),
                                  until=spec.get('until'),
                                  watermark=spec.get('watermark'),
                                  timeout=timeout))
        events.extend(repos[-1]['events'])

    incomplete = any(repo['incomplete'] for repo in repos)
    warnings = [w for repo in repos for w in repo['warnings']]
    spelling = {}
    collisions = set()
    for event in events:
        for side in ('a_path', 'b_path'):
            raw = event[side]
            if raw is None:
                continue
            key = raw.casefold()
            owner = (event['repo_id'], raw)
            if key in spelling and spelling[key] != owner:
                collisions.add(spelling[key])
                collisions.add(owner)
            spelling.setdefault(key, owner)
    if collisions:
        incomplete = True
        warnings.append('case-insensitive path collision across repositories')
        for event in events:
            if (event['repo_id'], event['a_path']) in collisions or \
                    (event['repo_id'], event['b_path']) in collisions:
                event['flags']['ambiguous'] = True
    events.sort(key=lambda e: (e['repo_id'], e['event_id']))
    return {'repos': repos, 'events': events,
            'incomplete': bool(incomplete), 'warnings': warnings}


def to_scope_events(collected):
    """Return the standard :mod:`gate.scope` event list for collected output."""
    events = collected.get('events') if isinstance(collected, dict) else collected
    if not isinstance(events, (list, tuple)):
        raise GateError(21, 'collected events shape')
    return [dict(event) for event in events]


def scope_candidate(collected):
    """Build the minimal history-completeness candidate for ``summarize``."""
    if not isinstance(collected, dict):
        raise GateError(21, 'collected output shape')
    return {'history_complete': not collected.get('incomplete', True),
            'logic': False}


collect = collect_repositories