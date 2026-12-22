"""Project-local dispatch accounting. Standard library only; never persist receipts."""
import argparse
import contextlib
import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
FIELDS = ('task_id', 'dispatch_id', 'status', 'started_at', 'completed_at',
          'retry_of', 'follow_up_of', 'model', 'input_tokens', 'output_tokens')


def ident(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise ValueError('invalid identifier')
    return value


def timestamp(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError('invalid timestamp')
    parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
    # dispatch-show documents naive dispatched_at as UTC.
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc).isoformat()


def project_path(project):
    base = (ROOT / 'projects').resolve(strict=True)
    raw = Path(project)
    if not raw.is_absolute() or raw.is_symlink():
        raise ValueError('absolute project directory required')
    resolved = raw.resolve(strict=True)
    if resolved.parent != base or not resolved.is_dir():
        raise ValueError('project must be a direct child of ROOT/projects')
    # Reject junction/symlink redirects, including paths that resolve elsewhere.
    if os.path.normcase(os.path.abspath(raw)) != os.path.normcase(str(resolved)):
        raise ValueError('redirected project path')
    return resolved


def clean(data):
    if not isinstance(data, dict):
        raise ValueError('record object required')
    out = {k: data.get(k) for k in FIELDS}
    for key in ('task_id', 'dispatch_id'):
        ident(out[key])
    for key in ('retry_of', 'follow_up_of'):
        if out[key] is not None:
            ident(out[key])
            if out[key] == out['dispatch_id']:
                raise ValueError('self reference')
    if out['status'] is not None:
        ident(out['status'])
    if out['model'] is not None and (not isinstance(out['model'], str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_./:@+\[\]-]{0,159}', out['model'])):
        raise ValueError('invalid model')
    for key in ('started_at', 'completed_at'):
        out[key] = timestamp(out[key])
    for key in ('input_tokens', 'output_tokens'):
        v = out[key]
        if v is not None and (type(v) is not int or v < 0):
            raise ValueError('tokens must be nonnegative integers or unknown')
    if out['started_at'] and out['completed_at'] and out['completed_at'] < out['started_at']:
        raise ValueError('completion precedes start')
    return out


def extract(payload, task, dispatch):
    """Extract only public allowlisted metadata, entirely in memory."""
    d = payload['result']['dispatch']
    if not isinstance(d, dict) or d.get('id') != dispatch or d.get('task_id') != task:
        raise ValueError('dispatch/task mismatch')
    return clean(dict(task_id=task, dispatch_id=dispatch, status=d.get('status'),
                      started_at=d.get('dispatched_at'), completed_at=d.get('completed_at'),
                      retry_of=d.get('retry_of_dispatch_id'), follow_up_of=d.get('follow_up_of_dispatch_id')))


@contextlib.contextmanager
def locked(project):
    lock = project / '.dispatch_usage.lock'
    fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        os.close(fd)
        yield
    finally:
        lock.unlink()


def ledger(project):
    path = project / 'dispatch_usage.json'
    if path.is_symlink() or (path.exists() and path.resolve().parent != project):
        raise ValueError('redirected ledger')
    if not path.exists():
        return path, []
    data = json.loads(path.read_text(encoding='utf-8'))
    if set(data) != {'schema', 'records'} or data['schema'] != 1 or not isinstance(data['records'], list):
        raise ValueError('invalid ledger')
    rows = [clean(r) for r in data['records']]
    if len({r['dispatch_id'] for r in rows}) != len(rows):
        raise ValueError('duplicate ledger dispatch')
    return path, rows


def record(project, incoming, correct_retry=False):
    project = project_path(project)
    incoming = clean(incoming)
    with locked(project):
        path, rows = ledger(project)
        old = next((r for r in rows if r['dispatch_id'] == incoming['dispatch_id']), None)
        if old:
            if old['task_id'] != incoming['task_id']:
                raise ValueError('task mismatch')
            merged = dict(old)
            for key, value in incoming.items():
                if value is None:
                    continue
                if old[key] is not None and old[key] != value and key not in ('status',):
                    if key != 'retry_of' or not correct_retry:
                        raise ValueError('conflicting metadata')
                merged[key] = value
            rows[rows.index(old)] = clean(merged)
        else:
            rows.append(incoming)
        # Cycles are invalid even when a predecessor was recorded later.
        edges = {r['dispatch_id']: r['retry_of'] for r in rows}
        for start in edges:
            seen = set()
            while start in edges and edges[start] is not None:
                if start in seen:
                    raise ValueError('retry cycle')
                seen.add(start)
                start = edges[start]
        temp = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', newline='\n',
                                             dir=project, prefix='.dispatch_usage.', delete=False) as f:
                temp = f.name
                json.dump({'schema': 1, 'records': rows}, f, ensure_ascii=False, indent=2)
                f.write('\n')
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp, path)
        finally:
            if temp and os.path.exists(temp):
                os.unlink(temp)


def summarize(rows):
    complete = [r for r in rows if r['started_at'] and r['completed_at']]
    duration = lambda r: (dt.datetime.fromisoformat(r['completed_at']) - dt.datetime.fromisoformat(r['started_at'])).total_seconds()
    # Span is unknown unless every record has a full time interval.
    span = ((max(r['completed_at'] for r in rows) and
             (dt.datetime.fromisoformat(max(r['completed_at'] for r in rows)) -
              dt.datetime.fromisoformat(min(r['started_at'] for r in rows))).total_seconds())
            if rows and len(complete) == len(rows) else None)
    groups = {}
    for r in rows:
        g = groups.setdefault(r['model'] or 'unknown', {'dispatches': 0})
        g['dispatches'] += 1
        for field in ('input_tokens', 'output_tokens'):
            g.setdefault(field + '_known_sum', 0)
            g.setdefault(field + '_known_records', 0)
            if r[field] is not None:
                g[field + '_known_sum'] += r[field]
                g[field + '_known_records'] += 1
    for g in groups.values():
        for field in ('input_tokens', 'output_tokens'):
            count = g[field + '_known_records']
            if not count:
                g[field + '_known_sum'] = None
            g[field + '_coverage'] = f"{count}/{g['dispatches']}"
    return {'dispatches': len(rows), 'explicit_retries': sum(r['retry_of'] is not None for r in rows),
            'follow_ups': sum(r['follow_up_of'] is not None for r in rows),
            'unknown_retry_records': sum(r['retry_of'] is None for r in rows),
            'wall_span_seconds': span, 'known_worker_seconds': sum(map(duration, complete)) if complete else None,
            'time_coverage': f'{len(complete)}/{len(rows)}', 'by_model': groups}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['record', 'summary'])
    parser.add_argument('--project', required=True)
    parser.add_argument('--task')
    parser.add_argument('--dispatch')
    parser.add_argument('--fetch', action='store_true', help='PM only: query exact task, verify expected dispatch')
    parser.add_argument('--correct-retry', action='store_true')
    parser.add_argument('--runtime-stdin', action='store_true', help='in-memory worker_done.runtime allowlist: model, input_tokens, output_tokens')
    for name in ('status', 'started-at', 'completed-at', 'retry-of', 'follow-up-of', 'model'):
        parser.add_argument('--' + name)
    parser.add_argument('--input-tokens', type=int)
    parser.add_argument('--output-tokens', type=int)
    args = parser.parse_args()
    try:
        project = project_path(args.project)
        if args.command == 'summary':
            with locked(project):
                _, rows = ledger(project)
            print(json.dumps(summarize(rows), ensure_ascii=False, indent=2))
        else:
            task, dispatch = ident(args.task), ident(args.dispatch)
            data = {k: getattr(args, k, None) for k in FIELDS}
            data.update(task_id=task, dispatch_id=dispatch)
            if args.runtime_stdin:
                runtime = json.load(sys.stdin)['worker_done']['runtime']
                if not isinstance(runtime, dict):
                    raise ValueError('runtime object required')
                for key in ('model', 'input_tokens', 'output_tokens'):
                    if runtime.get(key) is not None:
                        if data[key] is not None and data[key] != runtime[key]:
                            raise ValueError('runtime mismatch')
                        data[key] = runtime[key]
            # Compare canonical UTC instants, just as record/ledger do.
            data = clean(data)
            if args.fetch:
                result = subprocess.run(['orca', 'orchestration', 'dispatch-show', '--task', task, '--json'],
                                        capture_output=True, text=True, encoding='utf-8', timeout=30)
                if result.returncode:
                    raise ValueError('dispatch lookup failed')
                fetched = extract(json.loads(result.stdout), task, dispatch)
                for key, value in data.items():
                    if value is not None:
                        if fetched[key] is not None and fetched[key] != value:
                            raise ValueError('manual/receipt mismatch')
                        fetched[key] = value
                data = fetched
            record(project, data, args.correct_retry)
            print('recorded')
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError):
        # Never echo exceptions: they may contain raw receipt text, paths or secrets.
        parser.exit(1, 'dispatch_usage: operation rejected; old ledger preserved; check inputs/lock\n')


if __name__ == '__main__':
    main()
