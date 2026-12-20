import argparse
from base64 import b64decode, b64encode
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from uuid import uuid4

sys.dont_write_bytecode = True
from layout import ROOT, TEMPLATES, target_path, within

STATE = ".orca-workflow"
MANAGED = f"{STATE}/managed.json"
LOCK = f"{STATE}/lock"
STATES = {"prepared", "applying", "rollback_pending", "committed", "rolled_back"}


class Conflict(Exception):
    pass


def digest(data):
    return None if data is None else sha256(data).hexdigest()


def read(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def encode(data):
    return json.dumps(data, ensure_ascii=True, sort_keys=True, indent=2).encode() + b"\n"


def replace(path, data):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".ow-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def unpack(data):
    return None if data is None else b64decode(data, validate=True)


def pack(data):
    return None if data is None else b64encode(data).decode()


def run_name(run):
    if not isinstance(run, str) or not re.fullmatch(r"[0-9a-f]{32}", run):
        raise ValueError("invalid_run_id")
    return f"{STATE}/run-{run}.json"


def managed(data):
    if data is None:
        return {"head": None, "files": {}}
    value = json.loads(data)
    if set(value) != {"head", "files"} or not isinstance(value["files"], dict):
        raise ValueError("invalid_management")
    run_name(value["head"])
    if any(name not in TEMPLATES or not isinstance(code, str)
           or not re.fullmatch(r"[0-9a-f]{64}", code)
           for name, code in value["files"].items()):
        raise ValueError("invalid_management")
    return value


def journals(root):
    state = within(root, STATE)
    if not state.exists():
        return {}
    result = {}
    for entry in state.iterdir():
        if entry.name.lower().startswith("run-"):
            match = re.fullmatch(r"run-([0-9a-f]{32})\.json", entry.name)
            if not match:
                raise ValueError("invalid_journal_name")
            run = match[1]
            value = json.loads(within(root, run_name(run)).read_bytes())
            if value["run"] != run or value["target"] != str(root) or value["state"] not in STATES:
                raise ValueError("invalid_journal")
            result[run] = value
    return result


def plan(root, report):
    before = read(within(root, MANAGED))
    tracked = managed(before)["files"]
    edits = {}
    for name in TEMPLATES:
        path = within(root, name)
        for parent in path.parents:
            if parent == root:
                break
            if parent.exists() and not parent.is_dir():
                raise Conflict("occupied_parent")
        source = within(ROOT, name).read_bytes()
        current = read(path)
        expected = tracked.get(name)
        if (expected is not None and digest(current) != expected
                or expected is None and current not in (None, source)):
            action = "conflict"
        elif source == current:
            action = "unchanged"
        elif current is None:
            action = "create"
            edits[name] = (current, source)
        else:
            action = "update"
            edits[name] = (current, source)
        report["files"].append({"path": name, "action": action})
    if any(entry["action"] == "conflict" for entry in report["files"]):
        raise Conflict("content_conflict")
    return before, edits


@contextmanager
def lock(root):
    path = within(root, LOCK)
    try:
        stream = path.open("xb")
    except FileExistsError as exc:
        raise Conflict("locked_verify_owner_before_removal") from exc
    identity = os.fstat(stream.fileno())
    try:
        with stream:
            stream.write(encode({"pid": os.getpid()}))
            stream.flush()
            os.fsync(stream.fileno())
        yield
    finally:
        current = within(root, LOCK).stat()
        if not os.path.samestat(identity, current):
            raise Conflict("lock_identity_changed")
        path.unlink()


def save(root, txn, state):
    txn["state"] = state
    replace(within(root, run_name(txn["run"])), encode(txn))


def restore(root, txn):
    run = txn["run"]
    if txn["state"] == "rolled_back":
        return
    before = unpack(txn["management_before"])
    after = unpack(txn["management_after"])
    old_map = managed(before)
    new_map = managed(after)
    if new_map["head"] != run:
        raise ValueError("invalid_management_head")
    current = read(within(root, MANAGED))
    if current not in (before, after):
        raise Conflict("management_changed_or_newer_transaction")
    if txn["state"] == "committed" and current != after:
        raise Conflict("not_latest_transaction")
    directories = set()
    items = []
    seen = set()
    for item in txn["items"]:
        name = item["path"]
        old = unpack(item["old"])
        if (name not in TEMPLATES or name in seen or digest(old) != item["before"]
                or (old is not None and old_map["files"].get(name) != item["before"])
                or new_map["files"].get(name) != item["after"]):
            raise ValueError("invalid_backup")
        seen.add(name)
        path = within(root, name)
        directories.update(p.relative_to(root).as_posix() for p in path.parents if root in p.parents)
        items.append((name, old, item["after"]))
    if any(name not in directories for name in txn["created_dirs"]):
        raise ValueError("invalid_created_directory")
    conflicts = []
    actions = []
    for name, old, after_hash in reversed(items):
        path = within(root, name)
        current_file = read(path)
        if current_file == old:
            continue
        if digest(current_file) != after_hash:
            conflicts.append(name)
            continue
        actions.append((path, old))
    if conflicts:
        raise Conflict("restore_conflict: " + ", ".join(conflicts))
    save(root, txn, "rollback_pending")
    for path, old in actions:
        if old is None:
            path.unlink()
        else:
            replace(path, old)
    for name in reversed(txn["created_dirs"]):
        path = within(root, name)
        if path.is_dir() and not any(path.iterdir()):
            path.rmdir()
    path = within(root, MANAGED)
    if read(path) not in (before, after):
        raise Conflict("management_changed_during_restore")
    if before is None:
        path.unlink(missing_ok=True)
    elif read(path) != before:
        replace(path, before)
    save(root, txn, "rolled_back")


def apply(root, before, edits, report):
    run = uuid4().hex
    report["run_id"] = run
    tracked = dict(managed(before)["files"])
    items = []
    missing_dirs = set()
    for name, (old, new) in edits.items():
        tracked[name] = digest(new)
        items.append({"path": name, "old": pack(old), "before": digest(old), "after": digest(new)})
        path = within(root, name)
        missing_dirs.update(p.relative_to(root).as_posix() for p in path.parents
                            if root in p.parents and not p.exists())
    # Byte-identical preexisting files can be enrolled with the next change.
    for name in TEMPLATES:
        if name not in tracked:
            tracked[name] = digest(within(ROOT, name).read_bytes())
    after = encode({"head": run, "files": tracked})
    txn = {"run": run, "target": str(root), "items": items, "management_before": pack(before),
           "management_after": pack(after), "created_dirs": [],
           "planned_dirs": sorted(missing_dirs, key=lambda name: (name.count("/"), name))}
    save(root, txn, "prepared")
    try:
        save(root, txn, "applying")
        for name in txn["planned_dirs"]:
            within(root, name).mkdir()
            txn["created_dirs"].append(name)
            save(root, txn, "applying")
        for name, (old, new) in edits.items():
            path = within(root, name)
            if read(path) != old:
                raise Conflict("concurrent_file_change: " + name)
            replace(path, new)
        for name, expected in tracked.items():
            if digest(read(within(root, name))) != expected:
                raise Conflict("concurrent_file_change: " + name)
        path = within(root, MANAGED)
        if read(path) != before:
            raise Conflict("management_changed_during_apply")
        replace(path, after)
        save(root, txn, "committed")
    except (OSError, ValueError, Conflict) as exc:
        try:
            restore(root, txn)
            report["issues"].append("rolled_back")
        except (OSError, ValueError, Conflict):
            report["issues"].append("rollback_pending")
        report["issues"].append("recovery: --restore " + run)
        raise exc


def execute(args, report):
    root = target_path(args.target)
    report["target"] = str(root)
    if args.restore:
        run_name(args.restore)
    existing = journals(root)
    pending = [run for run, txn in existing.items() if txn["state"] not in {"committed", "rolled_back"}]
    if within(root, LOCK).exists():
        raise Conflict("locked_verify_owner_before_removal")
    if pending and (len(pending) != 1 or args.restore != pending[0]):
        report["run_id"] = pending[0]
        raise Conflict("recovery: --restore " + pending[0])
    if args.restore:
        if args.restore not in existing:
            raise Conflict("unknown_transaction")
        with lock(root):
            report["run_id"] = args.restore
            restore(root, journals(root)[args.restore])
        return
    before, edits = plan(root, report)
    if not args.apply or not edits:
        return
    root.mkdir(exist_ok=True)
    within(root, STATE).mkdir(exist_ok=True)
    with lock(root):
        if any(txn["state"] not in {"committed", "rolled_back"} for txn in journals(root).values()):
            raise Conflict("unfinished_transaction")
        report["files"].clear()
        before, edits = plan(root, report)
        if edits:
            apply(root, before, edits, report)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--target", required=True)
    parser.add_argument("--format", choices=("text", "json"), default="text")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--preview", action="store_true")
    mode.add_argument("--restore")
    args = parser.parse_args()
    report = {"mode": "restore" if args.restore else "apply" if args.apply else "preview",
              "target": None, "run_id": None, "files": [], "issues": [], "result": "ok"}
    code = 0
    try:
        execute(args, report)
    except Conflict as exc:
        report["issues"].append(str(exc))
        code = 3
    except (ValueError, KeyError, TypeError) as exc:
        report["issues"].append(exc.args[0] if type(exc) is ValueError else "invalid_data")
        code = 2
    except OSError:
        report["issues"].append("io_error")
        if args.restore:
            recovery = "recovery: --restore " + args.restore
            if recovery not in report["issues"]:
                report["issues"].append(recovery)
        code = 4
    if code:
        report["result"] = "blocked"
    if args.format == "json":
        print(json.dumps(report))
    else:
        print(report["mode"], report["result"], report["target"] or "")
        for row in report["files"]:
            print(row["action"], row["path"])
        for issue in report["issues"]:
            print(issue)
        if report["run_id"]:
            print("run_id", report["run_id"])
    return code


if __name__ == "__main__":
    raise SystemExit(main())
